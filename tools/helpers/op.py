"""
openproject.py — lightweight OpenProject API client using requests.
Drop-in replacement for pyopenproject dependency.
"""
import base64
import json
import requests
from settings import OPENPROJECT_URL, OPENPROJECT_API_KEY, PROJECT_IDS_DICT


class Project:
    def __init__(self, json_obj):
        self.__dict__ = json_obj

    def __str__(self):
        return json.dumps(self.__dict__)


class WorkPackage:
    def __init__(self, json_obj):
        self.__dict__ = json_obj

    def __str__(self):
        return json.dumps(self.__dict__)

class Status:
    """
    Class Status,
    emulates a status
    """
    def __init__(self, json_obj):
        """Constructor for class Status

        :param json_obj: The dict with the object data
        """
        self.__dict__ = json_obj

    def __str__(self):
        """
        Returns the object as a string JSON

        :return: JSON as a string
        """
        return json.dumps(self.__dict__)


def _headers():
    return {
        "Authorization": f"Basic {OPENPROJECT_API_KEY}",
        "Content-Type": "application/json",
    }


def find_project(project: Project) -> Project:
    r = requests.get(
        f"{OPENPROJECT_URL}/api/v3/projects/{project.id}",
        headers=_headers(),
    )
    r.raise_for_status()
    return Project(r.json())


def create_work_package(project: Project, wp: WorkPackage) -> WorkPackage:
    r = requests.post(
        f"{OPENPROJECT_URL}/api/v3/projects/{project.id}/work_packages",
        headers=_headers(),
        json=wp.__dict__,
    )
    r.raise_for_status()
    return WorkPackage(r.json())


def parse_task(project, title, attrs):
    kwargs = {}
    _links = {}

    description = attrs.get('description', dict(
        format='markdown', raw='Description TBD.',
        html='<p class="op-uc-p">Description TBD.</p>'
    ))

    _type = attrs.get('type', None)
    if _type:
        _links['type'] = dict(href=f"/api/v3/types/{_type.id}")

    priority = attrs.get('priority', None)
    if priority:
        _links['priority'] = dict(href=f"/api/v3/priorities/{priority.id}")

    status = attrs.get('status', None)
    if status:
        _links['status'] = dict(href=f"/api/v3/statuses/{status.id}")

    for key, api_key in [('author', 'author'), ('assignee', 'assignee'), ('responsible', 'responsible')]:
        val = attrs.get(key)
        if val:
            _links[api_key] = dict(href=f"/api/v3/users/{val}")

    for key, api_key in [('dueDate', 'dueDate'), ('startDate', 'startDate'), ('estimatedTime', 'estimatedTime')]:
        val = attrs.get(key)
        if val:
            kwargs[api_key] = val

    p = dict(href=f"/api/v3/projects/{project.id}", title=project.name)
    return dict(subject=title, project=p, description=description, _links=_links, **kwargs)


def create_new_task(title: str, project_name: str, **attrs):
    project_id = PROJECT_IDS_DICT[project_name]
    project = find_project(Project(dict(id=project_id)))
    if project is None:
        raise Exception(f"Project not found: {project_name}")

    d = parse_task(project, title, attrs)
    wp = create_work_package(project, WorkPackage(d))
    if wp is None:
        raise Exception(f"Failed to create task: {title}")
    return wp



class ProjectService:
    def __init__(self, url: str, headers: dict):
        self.url = url
        self.headers = headers

    def find(self, project: Project) -> Project:
        r = requests.get(
            f"{self.url}/api/v3/projects/{project.id}",
            headers=self.headers,
        )
        r.raise_for_status()
        return Project(r.json())


class WorkPackageService:
    def __init__(self, url: str, headers: dict):
        self.url = url
        self.headers = headers

    def create(self, wp: WorkPackage) -> WorkPackage:
        # OpenProject requires project id in the URL
        project_id = wp.__dict__.get('project', {}).get('href', '').split('/')[-1]
        r = requests.post(
            f"{self.url}/api/v3/projects/{project_id}/work_packages",
            headers=self.headers,
            json=wp.__dict__,
        )
        r.raise_for_status()
        return WorkPackage(r.json())


class OpenProject:
    def __init__(self, url: str, api_key: str):
        self.url = url.rstrip('/')
        token = base64.b64encode(f"apikey:{api_key}".encode()).decode()
        self._headers = {
            "Authorization": f"Basic {token}",
            "Content-Type": "application/json",
        }

    def get_project_service(self) -> ProjectService:
        return ProjectService(self.url, self._headers)

    def get_work_package_service(self) -> WorkPackageService:
        return WorkPackageService(self.url, self._headers)
