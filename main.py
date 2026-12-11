from langchain.tools import tool, ToolRuntime
from langgraph.prebuilt import ToolNode
from langgraph.graph import MessagesState, StateGraph, END, START
from langchain.messages import HumanMessage, SystemMessage, AIMessage
from langgraph.prebuilt import tools_condition
from langchain.chat_models import init_chat_model
from typing_extensions import Annotated, Literal, NotRequired, TypedDict
from langgraph.types import Command
import operator
from dotenv import load_dotenv
from langgraph.checkpoint.memory import InMemorySaver
from langchain_core.runnables import RunnableConfig
from langchain.agents import create_agent
import asyncio
from team import Team, TeamPlan
from pathlib import Path
import json
from uuid import uuid4
from langgraph.types import Send
import operator
from rich import print

load_dotenv(override=True)
checkpoint = InMemorySaver()
model = init_chat_model(model="openai:qwen-max", timeout=45, max_retries=1)
DATABASE = Path(__file__).with_name("teams.sqlite3")
MAX_ROUNDS = 8


class WorkflowState(MessagesState):
    teammates: NotRequired[list[tuple[str, str, str]]] # 队员列表
    team_id: NotRequired[str]
    rounds: Annotated[int, operator.add]
    report: NotRequired[str]

class WorkerInput(TypedDict):
    name: str
    team_id: str

async def decide(state: WorkflowState):
    teammates: dict[str, tuple[str, str, str]] = {}

    @tool
    def spawn_teammate(name: str, role: str, briefing: str) -> str:
        """Register one teammate with a distinct responsibility.

        Args:
            name: A unique, short name that teammates can use in messages.
            role: The responsibility this teammate owns for the current request.
            briefing: A self-contained assignment with the goal, relevant context,
                scope, expected deliverable, and any coordination needed.
        """
        name, role, briefing = name.strip(), role.strip(), briefing.strip()
        if not name or name.casefold() == "lead" or not role or not briefing:
            return "Provide a distinct name other than lead, a role, and a briefing."
        if name.casefold() in teammates:
            return "A teammate with this name has already been requested."
        teammates[name.casefold()] = (name, role, briefing)
        return "Teammate queued for dispatch after this turn."

    agent = create_agent(
        model,
        tools=[spawn_teammate],
        system_prompt=(
            "You are the team lead. Form a team when the user asks for one or when independent "
            "work or cross-checking would materially improve the result. Otherwise, answer directly "
            "in the user's language. Choose the team size, names, and roles from the current request. "
            "Honor any team size, names, or roles the user specifies and give each teammate a distinct scope. "
            "Teammates do not receive this conversation history. In each briefing, include the relevant "
            "facts and constraints from the request, what the teammate owns, what they should deliver, "
            "and whom to notify or consult when coordination is needed. Teammates can reason and "
            "coordinate using text tools. Call spawn_teammate once per teammate, then let the workflow "
            "plan the shared tasks and produce the final answer."
        ),
    )

    result = await agent.ainvoke(
        {"messages": state["messages"]},
        {"recursion_limit": 24},
    )
    answer = result["messages"][-1].content

    if teammates:
        print(f"组队的结果")
        print(teammates)
        return {"teammates": list(teammates.values())}
    return {"messages": [AIMessage(content=answer)],}

async def after_decision(state: WorkflowState):
    return "plan_tasks" if state.get("teammates") else END

async def plan_tasks(state: WorkflowState):
    goal = state["messages"][-1].text.strip()
    if not goal:
        raise ValueError("Task planning requires a user message with text.")
    teammates = state["teammates"]
    planner = model.with_structured_output(TeamPlan, method="function_calling")
    plan = await planner.ainvoke(
        "Create a shared task list for this goal and these teammates. "
        "If the user explicitly lists tasks, return exactly one entry per listed task. "
        "Preserve the requested IDs and dependencies and do not add entries. "
        "Otherwise, derive the tasks from the goal and the teammates' scopes. "
        "Give each task a distinct deliverable that one teammate can complete using text reasoning. "
        "Use short, unique IDs. Allow independent tasks to proceed in parallel and add "
        "a dependency only when another task's result is required before work can start. "
        "Include the intended teammate, necessary context, expected output, and completion criteria "
        "in each task description. Preserve any coordination steps requested by the user. "
        "Claiming a task, reading or sending messages, and submitting a result are "
        "steps within a task. Never give those steps their own task IDs. "
        "The lead's closing summary happens after the tasks finish. Do not add it "
        "as a task unless the user explicitly lists it as one. "
        "Before returning, check that every ID corresponds to a deliverable and "
        "every dependency references an ID in the returned list. "
        f"\nGoal: {goal}\nRequested teammates (name, role, briefing): "
        f"{json.dumps(teammates, ensure_ascii=False)}"
    )
    database = DATABASE
    # todo: 检查是否有没完成的团队信息
    # 写入团队和成员信息
    print(f"计划表的结果")
    print(plan)
    team = Team(database, uuid4().hex[:12])
    team.database.parent.mkdir(parents=True, exist_ok=True)
    team.initialize()
    team.create(goal, plan, teammates)
    return {"team_id": team.id}

def route(state: WorkflowState):
    team_id = state.get("team_id")
    if team_id is None:
        return END
    team = Team(DATABASE, team_id)
    if all(task["status"] == "completed" for task in team.tasks()):
        return "summarize"
    if state.get("rounds", 0) >= MAX_ROUNDS:
        return END
    return [Send("worker", {"name": name, "team_id": team_id}) for name in team.members()]

async def worker(state: WorkerInput):
    name = state["name"]
    team = Team(DATABASE, state["team_id"])
    # 让队友开始工作
    try:
        await team.turn(
            model,
            name,
            "Read your inbox and respond if needed. Resume your in-progress task first. "
            "Otherwise claim an available task. Do the work and call complete_task when ready. "
            "If you need a teammate's input, send a message and yield this turn.",
        )
    except Exception as error:
        raise RuntimeError(f"Worker {name} failed: {error}") from error
    return {}

async def summarize(state: WorkflowState):
    # 通过lead来收集汇总结果
    team = Team(DATABASE, state["team_id"])
    tasks = json.dumps(team.tasks(), ensure_ascii=False)
    report = await team.turn(
        model,
        "lead",
        "Summarize the completed results in the language of the team goal. "
        f"Task results: {tasks}",
    )
    with team.connection() as db:
        db.execute("UPDATE teams SET report = ? WHERE id = ?", (report, team.id))
    # 最后团队结果拿到了
    return {"report": report, "messages": [AIMessage(content=report)]}

def advance_round(state: WorkflowState):
    return {"rounds": 1}

builder = StateGraph(WorkflowState)
builder.add_node("decide", decide)
builder.add_node("plan_tasks", plan_tasks)
builder.add_node("worker", worker)
builder.add_node("summarize", summarize)
builder.add_node("advance_round", advance_round)

builder.add_edge(START, "decide")
builder.add_conditional_edges("decide", after_decision, ["plan_tasks", END])

routes = ["worker", "summarize", END]
builder.add_conditional_edges("plan_tasks", route, routes)
builder.add_edge("summarize", END)
builder.add_edge("worker", "advance_round")
builder.add_conditional_edges("advance_round", route, routes)

graph = builder.compile()
config: RunnableConfig = {
    "configurable": {"thread_id": "1"},
    "recursion_limit": 2 * MAX_ROUNDS + 4,
}

PROMPT = """
请组建一个两人 Agent Team，模拟审核一个订单折扣规则。一个人分析快速排序，一个人分析冒泡排序
"""

async def main():
    result = await graph.ainvoke({
        "messages": [HumanMessage(PROMPT)],
    })
    print(result)

if __name__ == "__main__":
    asyncio.run(main())
