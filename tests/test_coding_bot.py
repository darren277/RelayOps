""""""

# curl -X POST "https://relayops.yourdomain.com/glitchtip?token=<your-token>" \
#   -H "Content-Type: application/json" \
#   -d '{
#     "id": "test-001",
#     "title": "TypeError: cannot read property of undefined",
#     "culprit": "app/utils.py in process_request",
#     "level": "error",
#     "count": 1,
#     "status": "unresolved",
#     "permalink": "https://glitchtip.arsmedicatech.com/issues/test-001",
#     "project": {"id": 1, "name": "arsmedicatech-backend"}
#   }'
import json
import base64

import requests

from settings import GLITCHTIP_WEBHOOK_TOKEN
REPO = "ArsMedicaTech/testing"


def test_op_status():
    # curl -u apikey:<your-key> https://op.arsmedicatech.com/api/v3/projects/2
    from settings import OPENPROJECT_URL, OPENPROJECT_API_KEY
    op_url = f"{OPENPROJECT_URL}/api/v3/projects/2"

    token = base64.b64encode(f"apikey:{OPENPROJECT_API_KEY}".encode()).decode()
    response = requests.get(op_url, headers={
        "Authorization": f"Basic {token}",
        "Content-Type": "application/json"
    })
    if response.status_code != 200:
        print(f"Request failed with status code {response.status_code}")
        print(response.text)
    else:
        return True


def test_coding_bot():
    data = {
        "id": "test-001",
        "title": "TypeError: cannot read property of undefined",
        "culprit": "app/utils.py in process_request",
        "level": "error",
        "count": 1,
        "status": "unresolved",
        "permalink": "https://glitchtip.arsmedicatech.com/issues/test-001",
        "project": {"id": 1, "name": "arsmedicatech-backend"}
    }

    headers = {
        "Content-Type": "application/json",
    }

    url = f"https://relayops.arsmedicatech.com/glitchtip?token={GLITCHTIP_WEBHOOK_TOKEN}&repo={REPO}"

    if not test_op_status():
        raise Exception("OpenProject not live")

    response = requests.post(url, data=json.dumps(data), headers=headers)

    if response.status_code != 200:
        print(f"Request failed with status code {response.status_code}")
        print(response.text)

    assert response.status_code == 200

    #assert response.json() == {"id": "test-001"}

if __name__ == "__main__":
    if False == True: test_coding_bot()
# kubectl -n agents get jobs -w
# If needed: kubectl -n agents delete jobs --all
