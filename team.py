from pathlib import Path
from contextlib import contextmanager
import sqlite3
from pydantic import BaseModel, Field
from init import SCHEMA
from uuid import uuid4
import json
from rich import print
from langchain.tools import tool
from langchain.agents import create_agent
from langchain.messages import HumanMessage
from langchain_core.messages import messages_from_dict, messages_to_dict

class TaskPlan(BaseModel):
    id: str
    description: str
    depends_on: list[str] = Field(default_factory=list)


class TeamPlan(BaseModel):
    tasks: list[TaskPlan] = Field(min_length=1)

class Team:
    def __init__(self, database: Path, team_id: str):
        self.database = database
        self.id = team_id

    @contextmanager
    def connection(self):
        connection = sqlite3.connect(self.database)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def initialize(self):
        with self.connection() as db:
            db.executescript(SCHEMA)

    def create(self, goal: str, plan: TeamPlan, teammates=list[tuple[str, str, str]]):
        remaining = {task.id: set(task.depends_on) for task in plan.tasks}
        if len(remaining) != len(plan.tasks):
            raise ValueError("Task IDs must be unique.")
        while remaining:
            ready = {key for key, dependencies in remaining.items() if not dependencies}
            if not ready:
                raise ValueError("Task dependencies contain a cycle or an unknown ID.")
            remaining = {
                key: dependencies - ready
                for key, dependencies in remaining.items()
                if key not in ready
            }
        with self.connection() as db:
            # | `goal: str` | 整支团队要完成的目标 | `"检查接口的测试覆盖"` |
            db.execute("INSERT INTO teams (id, goal) VALUES (?, ?)", (self.id, goal))
            # 先生成队长
            db.execute(
                "INSERT INTO agents (team_id, name, role, briefing, thread_id) "
                "VALUES (?, 'lead', 'Coordinator', ?, ?)",
                (self.id, goal, uuid4().hex),
            )
            # plan = TeamPlan(tasks=[
            #     TaskPlan(id="design", description="确定接口格式"),
            #     TaskPlan(id="test", description="检查测试用例", depends_on=["design"]),
            # ])
            db.executemany(
                "INSERT INTO tasks (team_id, id, description) VALUES (?, ?, ?)",
                [(self.id, task.id, task.description) for task in plan.tasks],
            )
            db.executemany(
                "INSERT INTO dependencies VALUES (?, ?, ?)",
                [
                    (self.id, task.id, item)
                    for task in plan.tasks
                    for item in task.depends_on
                ],
            )
            # teammates = [
            #     ("reviewer", "代码审查员", "检查接口逻辑和输入边界"),
            #     ("tester", "测试审查员", "检查测试覆盖并核实遗漏的用例"),
            # ]
            db.executemany(
                "INSERT INTO agents (team_id, name, role, briefing, thread_id) VALUES (?, ?, ?, ?, ?)",
                [
                    (self.id, name, role, briefing, uuid4().hex)
                    for name, role, briefing in teammates
                ],
            )
    def tasks(self):
        with self.connection() as db:
            return [dict(row) for row in db.execute(
                """SELECT t.id, t.description, t.status, t.assignee, t.result,
                          EXISTS (
                              SELECT 1 FROM dependencies d JOIN tasks p
                              ON p.team_id = d.team_id AND p.id = d.prerequisite
                              WHERE d.team_id = t.team_id AND d.task_id = t.id
                                AND p.status <> 'completed'
                          ) AS blocked
                   FROM tasks t WHERE t.team_id = ? ORDER BY t.rowid""",
                (self.id,),
            )]
        
    def claim(self, name: str, task_id: str):
        with self.connection() as db:
            cursor = db.execute(
                """UPDATE tasks SET status = 'in_progress', assignee = ?
                   WHERE team_id = ? AND id = ? AND status = 'pending'
                     AND NOT EXISTS (
                         SELECT 1 FROM dependencies d JOIN tasks p
                         ON p.team_id = d.team_id AND p.id = d.prerequisite
                         WHERE d.team_id = tasks.team_id AND d.task_id = tasks.id
                           AND p.status <> 'completed'
                     )""",
                (name, self.id, task_id),
            )
            return bool(cursor.rowcount)
        
    def complete(self, name: str, task_id: str, result: str):
        with self.connection() as db:
            cursor = db.execute(
                """UPDATE tasks SET status = 'completed', result = ?
                   WHERE team_id = ? AND id = ? AND assignee = ? AND status = 'in_progress'""",
                (result, self.id, task_id, name),
            )
            return bool(cursor.rowcount)

    def members(self):
        with self.connection() as db:
            return [row["name"] for row in db.execute(
                "SELECT name FROM agents WHERE team_id = ? AND name <> 'lead' ORDER BY rowid",
                (self.id,),
            )]

    def tools(self, name: str):
        @tool
        def spawn_teammate(name: str, role: str, briefing: str) -> str:
            """Register a teammate to run in the next parallel dispatch."""
            name = name.strip()
            if not name or name == "lead":
                return "Choose a non-empty teammate name other than lead."
            with self.connection() as db:
                cursor = db.execute(
                    """INSERT INTO agents (team_id, name, role, briefing, thread_id)
                       VALUES (?, ?, ?, ?, ?) ON CONFLICT (team_id, name) DO NOTHING""",
                    (self.id, name, role, briefing, uuid4().hex),
                )
                return "Teammate registered." if cursor.rowcount else "Name already exists."

        @tool
        def list_tasks() -> str:
            """List shared tasks, including whether each task is blocked."""
            return json.dumps(self.tasks(), ensure_ascii=False)

        # 认领任务
        @tool
        def claim_task(task_id: str) -> str:
            """Claim an available task in your own name."""
            return "Claimed." if self.claim(name, task_id) else "Task unavailable."

        @tool
        def send_message(to: str, content: str) -> str:
            """Send a message to a named teammate or to lead."""
            with self.connection() as db:
                cursor = db.execute(
                    """INSERT INTO messages (team_id, sender, recipient, content)
                       SELECT team_id, ?, name, ? FROM agents WHERE team_id = ? AND name = ?""",
                    (name, content, self.id, to),
                )
                return "Message saved." if cursor.rowcount else "Recipient does not exist."

        @tool
        def complete_task(task_id: str, result: str) -> str:
            """Submit the result for a task you own and mark it completed."""
            if not result.strip():
                return "A non-empty result is required."
            return "Completed." if self.complete(name, task_id, result) else "Task is not yours or is not in progress."

        if name == "lead":
            return [list_tasks, send_message]
        return [list_tasks, claim_task, send_message, complete_task]

    # 执行单个成员的一轮工作。读取该成员的角色、历史消息和未处理收件，
    # 然后创建可以调用其专属工具的 LangChain Agent。负责人也用同一个入口。
    async def turn(self, model, name: str, instruction: str):
        with self.connection() as db:
            member = db.execute(
                "SELECT * FROM agents WHERE team_id = ? AND name = ?", (self.id, name)
            ).fetchone()
            inbox = [dict(row) for row in db.execute(
                """SELECT id, sender, content FROM messages
                   WHERE team_id = ? AND recipient = ? AND processed = 0 ORDER BY id""",
                (self.id, name),
            )]
        agent = create_agent(
            model,
            tools=self.tools(name),
            system_prompt=f"You are {name}, role: {member['role']}. Briefing: {member['briefing']}",
        )
        message = HumanMessage(
            f"{instruction}\nTeammates: {', '.join(self.members())}"
            f"\nNew inbox messages: {json.dumps(inbox, ensure_ascii=False)}"
        )
        history = messages_from_dict(json.loads(member["history"]))
        # 这里实际发起模型与工具调用循环。历史来自 SQLite，当前轮的提示还会带上邮箱内容。
        # 同一个模型配置可供多个成员使用，每个成员通过自己的消息历史保持上下文独立。
        result = await agent.ainvoke(
            {"messages": [*history, message]},
            {"configurable": {"thread_id": member["thread_id"]}, "recursion_limit": 24},
        )
        print(f"队友：{name} 的结果")
        print(result)
        # 本轮成功返回后，在一个事务里保存完整对话，并把轮次开始时读取的消息标为已处理。
        # 本轮执行期间新收到的消息会留到后续轮次。若模型调用中断，对话仍停在上次保存点，
        # 但已经提交的工具操作（例如任务认领）会保留。
        with self.connection() as db:
            db.execute(
                "UPDATE agents SET history = ? WHERE team_id = ? AND name = ?",
                (json.dumps(messages_to_dict(result["messages"]), ensure_ascii=False), self.id, name),
            )
            db.executemany(
                "UPDATE messages SET processed = 1 WHERE id = ?",
                [(item["id"],) for item in inbox],
            )
        return result["messages"][-1].text
