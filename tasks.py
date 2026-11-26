""""""
from celery import Celery
import json
import requests
import openai
from settings import LLM_API_KEY, CODING_BOT_IMAGE_FULL, CODING_BOT_DEPLOYMENT, GH_USER, GH_EMAIL, GLITCHTIP_BASE_URL
from llm.tools.op import search_wiki_tool, search_wiki
from llm.tools.op import create_work_package_tool, create_work_package
from llm.tools.op import provide_work_package_output_tool
from llm.outputs.op import WorkPackageOutput
from pydantic import ValidationError

from kubernetes import client, config

from settings import CELERY_BROKER_URL


MAX_TOOL_CALLS = 5


celery = Celery('tasks', broker=CELERY_BROKER_URL)


ENDPOINTS = dict(
    llm_create_task=dict(
        prompt="You are a helpful expert project management assistant. Please create a new task in OpenProject. If the task is particularly unstructured, try to fill in the details as best as you can and use the 'Provide Work Package Output' tool to provide the structured data if necessary.",
        tools=[create_work_package_tool, provide_work_package_output_tool]
    ),
    llm_wiki=dict(
        prompt="You are a helpful expert project management assistant. Please search the OpenProject wiki for information on the topic.",
        tools=[search_wiki_tool]
    )
)


def my_llm_call(endpoint: str, prompt: str) -> str:
    import openai
    import asyncio

    client = openai.OpenAI(api_key=LLM_API_KEY)

    model = 'gpt-4o-mini'

    messages = [
        #{"role": "system", "content": "You are a helpful expert project management assistant."},
        {"role": "system", "content": ENDPOINTS[endpoint]['prompt']},
        {"role": "user", "content": prompt},
    ]

    result = client.chat.completions.create(
        model=model,
        messages=messages,
        tools=ENDPOINTS[endpoint]['tools'],
        tool_choice='auto'
    )

    print('result:', result)

    if not result:
        return "Error calling LLM endpoint"

    n = 0

    #response = result.choices[0].message.content
    choices = result.choices
    top_choice = choices[0]
    tool_calls = top_choice.message.tool_calls

    if not tool_calls:
        return top_choice.message.content

    active_tool_calls = True

    while active_tool_calls:
        if n > MAX_TOOL_CALLS:
            return "Error calling LLM endpoint (too many iterations for some reason)."
        loop = asyncio.get_event_loop()

        for tool_call in tool_calls:
            print('tool_call:', tool_call)
            function_name = tool_call.function.name
            arguments = json.loads(tool_call.function.arguments)

            if function_name == 'search_wiki':
                if loop.is_running(): tool_result = asyncio.ensure_future(search_wiki(**arguments, llm_client=client))
                else: tool_result = loop.run_until_complete(search_wiki(**arguments, llm_client=client))
                content = json.dumps(tool_result)
            elif function_name == 'create_work_package':
                tool_result = create_work_package(**arguments)
                content = json.dumps(tool_result)
            elif function_name == 'provide_work_package_output':
                try:
                    structured_data = WorkPackageOutput.parse_obj(arguments)
                    print("Parsed structured data:", structured_data)
                    content = "Successfully parsed output. Now saving to OpenProject...\n"
                    tool_result = create_work_package(**structured_data)
                    content += json.dumps(tool_result)
                except ValidationError as ve:
                    raise Exception(f"LLM output validation failed: {ve}")
            else:
                raise Exception(f'Unknown function name: {function_name}')

            messages.append({"role": "function", "name": function_name, "content": content})

        print(f"ABOUT TO CALL {n}th TIME")
        result = client.chat.completions.create(
            model=model,
            messages=messages,
            tools=ENDPOINTS[endpoint]['tools'],
            tool_choice='auto'
        )

        n += 1
        choices = result.choices
        top_choice = choices[0]
        tool_calls = top_choice.message.tool_calls

        if not tool_calls:
            active_tool_calls = False

    print('result:', result)

    print("ABOUT TO RETURN")

    return result.choices[0].message.content


@celery.task
def process_llm(endpoint: str, prompt: str, response_url: str):
    # 1) Call LLM (this might take a while)
    # (Placeholder code. Adjust to your own LLM library.)
    result_text = my_llm_call(endpoint, prompt)

    # 2) Use the Slack response_url to POST the final answer
    payload = {
        "response_type": "in_channel",  # or "ephemeral"
        "text": result_text
    }
    requests.post(response_url, json=payload)


@celery.task
def launch_agent_job(issue_id: str, repo: str, namespace: str = "agents"):
    # In-cluster: uses the pod's service account.
    # Local dev: falls back to your kubeconfig.
    try:
        config.load_incluster_config()
    except config.ConfigException:
        config.load_kube_config()

    batch = client.BatchV1Api()

    # Idempotency: skip if an active Job already exists for this issue
    existing = batch.list_namespaced_job(
        namespace=namespace,
        label_selector=f"glitchtip-issue={issue_id}",
    )
    if any(j.status.active for j in existing.items):
        return {"status": "already_running", "issue": issue_id}

    job = client.V1Job(
        metadata=client.V1ObjectMeta(
            generate_name=f"${CODING_BOT_DEPLOYMENT}-{issue_id}-",
            labels={"app": CODING_BOT_DEPLOYMENT, "glitchtip-issue": issue_id},
        ),
        spec=client.V1JobSpec(
            backoff_limit=1,
            ttl_seconds_after_finished=3600,
            active_deadline_seconds=1800,
            template=client.V1PodTemplateSpec(
                metadata=client.V1ObjectMeta(labels={"app": CODING_BOT_DEPLOYMENT}),
                spec=client.V1PodSpec(
                    restart_policy="Never",
                    containers=[client.V1Container(
                        name="agent",
                        image=CODING_BOT_IMAGE_FULL,
                        env=[
                            client.V1EnvVar(name="GH_USER", value=GH_USER),
                            client.V1EnvVar(name="GH_EMAIL", value=GH_EMAIL),
                            client.V1EnvVar(name="TASK_ID", value=issue_id),
                            client.V1EnvVar(name="REPO", value=repo),
                            client.V1EnvVar(name="GLITCHTIP_BASE_URL", value=GLITCHTIP_BASE_URL),
                            client.V1EnvVar(name="GH_PAT", value_from=client.V1EnvVarSource(
                                secret_key_ref=client.V1SecretKeySelector(name="coding-bot-gh", key="pat"))),
                            client.V1EnvVar(name="OPENAI_API_KEY", value_from=client.V1EnvVarSource(
                                secret_key_ref=client.V1SecretKeySelector(name="coding-bot-openai", key="api-key"))),
                            client.V1EnvVar(name="GLITCHTIP_TOKEN", value_from=client.V1EnvVarSource(
                                secret_key_ref=client.V1SecretKeySelector(name="coding-bot-glitchtip", key="token"))),
                        ],
                        resources=client.V1ResourceRequirements(
                            requests={"cpu": "250m", "memory": "512Mi"},
                            limits={"cpu": "1", "memory": "2Gi"},
                        ),
                    )],
                ),
            ),
        ),
    )
    created = batch.create_namespaced_job(namespace=namespace, body=job)
    return {"status": "launched", "job": created.metadata.name}
