import json
import secrets
from fastapi import Request, HTTPException
from fastapi.responses import HTMLResponse
import httpx
import asyncio
import requests
from urllib.parse import quote
from integrations.integration_item import IntegrationItem

from redis_client import add_key_value_redis, get_value_redis, delete_key_redis

CLIENT_ID = '692ff9a0-ed22-4dad-90e4-7f83f7e1ab7a'
CLIENT_SECRET = '05dcf4de-d887-4839-8dee-a72fddd95ecb'
REDIRECT_URI = 'http://localhost:8000/integrations/hubspot/oauth2callback'
SCOPE = 'crm.objects.contacts.read crm.objects.companies.read crm.objects.deals.read'

authorization_url = f'https://app.hubspot.com/oauth/authorize?client_id={CLIENT_ID}&redirect_uri={quote(REDIRECT_URI)}&scope={quote(SCOPE)}'


async def authorize_hubspot(user_id, org_id):
    state_data = {
        'state': secrets.token_urlsafe(32),
        'user_id': user_id,
        'org_id': org_id
    }
    encoded_state = json.dumps(state_data)
    await add_key_value_redis(f'hubspot_state:{org_id}:{user_id}', encoded_state, expire=600)

    return f'{authorization_url}&state={quote(encoded_state)}'


async def oauth2callback_hubspot(request: Request):
    if request.query_params.get('error'):
        raise HTTPException(status_code=400, detail=request.query_params.get('error_description') or request.query_params.get('error'))

    code = request.query_params.get('code')
    encoded_state = request.query_params.get('state')
    state_data = json.loads(encoded_state)

    original_state = state_data.get('state')
    user_id = state_data.get('user_id')
    org_id = state_data.get('org_id')

    saved_state = await get_value_redis(f'hubspot_state:{org_id}:{user_id}')

    if not saved_state or original_state != json.loads(saved_state).get('state'):
        raise HTTPException(status_code=400, detail='State does not match.')

    async with httpx.AsyncClient() as client:
        response, _ = await asyncio.gather(
            client.post(
                'https://api.hubapi.com/oauth/v1/token',
                data={
                    'grant_type': 'authorization_code',
                    'client_id': CLIENT_ID,
                    'client_secret': CLIENT_SECRET,
                    'redirect_uri': REDIRECT_URI,
                    'code': code,
                },
                headers={
                    'Content-Type': 'application/x-www-form-urlencoded',
                }
            ),
            delete_key_redis(f'hubspot_state:{org_id}:{user_id}'),
        )

    await add_key_value_redis(f'hubspot_credentials:{org_id}:{user_id}', json.dumps(response.json()), expire=600)

    close_window_script = """
    <html>
        <script>
            window.close();
        </script>
    </html>
    """
    return HTMLResponse(content=close_window_script)


async def get_hubspot_credentials(user_id, org_id):
    credentials = await get_value_redis(f'hubspot_credentials:{org_id}:{user_id}')
    if not credentials:
        raise HTTPException(status_code=400, detail='No credentials found.')
    credentials = json.loads(credentials)
    await delete_key_redis(f'hubspot_credentials:{org_id}:{user_id}')

    return credentials


def create_integration_item_metadata_object(response_json: dict, item_type: str) -> IntegrationItem:
    props = response_json.get('properties', {})

    if item_type == 'Contact':
        first_name = props.get('firstname', '')
        last_name = props.get('lastname', '')
        email = props.get('email', '')
        name = f"{first_name} {last_name}".strip() or email or f"Contact {response_json.get('id')}"
    elif item_type == 'Company':
        name = props.get('name') or props.get('domain') or f"Company {response_json.get('id')}"
    elif item_type == 'Deal':
        name = props.get('dealname') or f"Deal {response_json.get('id')}"
    else:
        name = f"{item_type} {response_json.get('id')}"

    return IntegrationItem(
        id=response_json.get('id'),
        name=name,
        type=item_type,
        creation_time=response_json.get('createdAt') or props.get('createdate'),
        last_modified_time=response_json.get('updatedAt') or props.get('hs_lastmodifieddate'),
    )


async def get_items_hubspot(credentials) -> list[IntegrationItem]:
    if isinstance(credentials, str):
        credentials = json.loads(credentials)

    access_token = credentials.get('access_token')
    headers = {'Authorization': f'Bearer {access_token}'}
    list_of_integration_item_metadata = []

    endpoints = [
        ('https://api.hubapi.com/crm/v3/objects/contacts', 'Contact'),
        ('https://api.hubapi.com/crm/v3/objects/companies', 'Company'),
        ('https://api.hubapi.com/crm/v3/objects/deals', 'Deal'),
    ]

    for url, item_type in endpoints:
        response = requests.get(url, headers=headers)
        if response.status_code == 200:
            results = response.json().get('results', [])
            for item in results:
                integration_item = create_integration_item_metadata_object(item, item_type)
                list_of_integration_item_metadata.append(integration_item)

    print(f'list_of_integration_item_metadata: {list_of_integration_item_metadata}')
    return list_of_integration_item_metadata