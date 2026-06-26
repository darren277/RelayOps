""""""
from mcp_init import mcp

from typing import Optional

from tools.helpers.op import OpenProject

from settings import OPENPROJECT_URL, OPENPROJECT_API_KEY, PROJECT_IDS_DICT

op = OpenProject(url=OPENPROJECT_URL, api_key=OPENPROJECT_API_KEY)


@mcp.tool(tags={"openproject"})
def create_openproject_task(title: str,
                            project_name: str = "Scrum project",
                            description: Optional[str] = None) -> str:
    """
    Create a new task in OpenProject with the given title and project name.
    """
    if project_name not in PROJECT_IDS_DICT:
        raise ValueError(f"Unknown project: {project_name}")

    project_id = PROJECT_IDS_DICT[project_name]
    project = Project(dict(id=project_id))

    try:
        op.get_project_service().find(project)
    except Exception as e:
        raise RuntimeError(f"Failed to fetch project: {e}")

    try:
        task = op.get_work_package_service().create(
            WorkPackage(
                dict(
                    subject=title,
                    project=dict(href=f"/api/v3/projects/{project_id}", title=project_name),
                    type=dict(href=f"/api/v3/types/{TASK_TYPES['task']}", title="task"),
                    description=description or "Auto-created task"
                )
            )
        )
    except Exception as e:
        raise RuntimeError(f"Failed to create task: {e}")

    return f"{OPENPROJECT_URL}/work_packages/{task.id}"
