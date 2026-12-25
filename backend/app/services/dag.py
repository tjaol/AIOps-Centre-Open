"""Task dependency DAG helpers (spec §5.2)."""

from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Task, TaskDependency
from app.services.errors import Conflict, DomainError


def _edges(session: Session, project_id: int) -> dict[int, set[int]]:
    rows = session.execute(
        select(TaskDependency.task_id, TaskDependency.depends_on_task_id)
        .join(Task, Task.id == TaskDependency.task_id)
        .where(Task.project_id == project_id)
    ).all()
    graph: dict[int, set[int]] = defaultdict(set)
    for task_id, dep in rows:
        graph[task_id].add(dep)
    return graph


def would_create_cycle(graph: dict[int, set[int]], task_id: int, deps: set[int]) -> bool:
    """True if task_id -> deps closes a cycle (some dep reaches task_id)."""
    stack = list(deps)
    seen: set[int] = set()
    while stack:
        node = stack.pop()
        if node == task_id:
            return True
        if node in seen:
            continue
        seen.add(node)
        stack.extend(graph.get(node, ()))
    return False


def set_dependencies(session: Session, task: Task, depends_on: list[int]) -> None:
    deps = set(depends_on)
    if task.id in deps:
        raise DomainError("a task cannot depend on itself", code="dependency_cycle")
    if deps:
        found = session.execute(select(Task.id, Task.project_id).where(Task.id.in_(deps))).all()
        if len(found) != len(deps):
            raise DomainError("unknown dependency task id", code="dependency_unknown")
        if any(pid != task.project_id for _, pid in found):
            raise DomainError("dependencies must be in the same project", code="dependency_project")
    graph = _edges(session, task.project_id)
    graph[task.id] = set()
    if would_create_cycle(graph, task.id, deps):
        raise Conflict("dependency would create a cycle", code="dependency_cycle")
    for row in session.scalars(select(TaskDependency).where(TaskDependency.task_id == task.id)):
        session.delete(row)
    session.flush()
    for dep in sorted(deps):
        session.add(TaskDependency(task_id=task.id, depends_on_task_id=dep))
    session.flush()


def dependency_ids(session: Session, task_id: int) -> list[int]:
    return list(
        session.scalars(
            select(TaskDependency.depends_on_task_id).where(TaskDependency.task_id == task_id)
        ).all()
    )


def unmet_dependencies(session: Session, task: Task) -> list[int]:
    rows = session.execute(
        select(Task.id, Task.state)
        .join(TaskDependency, TaskDependency.depends_on_task_id == Task.id)
        .where(TaskDependency.task_id == task.id)
    ).all()
    return [tid for tid, state in rows if state != "completed"]
