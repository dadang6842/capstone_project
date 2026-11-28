"""ChatGPT 커넥터용 MCP 서버.

mcp_adapter.register_import_tool에 인증(토큰 검사)과 저장 콜백을 붙여 HTTP로 띄운다.
  - 주소: https://ai-archive.shop/mcp (Nginx가 이 컨테이너 8000번으로 넘김)
  - 인증: ChatGPT가 붙여 보내는 access token(백엔드 /oauth/token이 발급, HS256)을 FastMCP가 검사한다.
          토큰이 없거나 틀리면 401 + 보호 리소스 메타데이터 주소를 알려 줘서 ChatGPT가 로그인 화면을 띄운다.
  - 저장: 수집이 끝나면 같은 토큰을 그대로 백엔드 POST /api/v1/mcp/captures에 넘긴다.
          user_id는 백엔드가 토큰의 sub에서 꺼낸다 (모델이 user_id를 넘기지 않는다).
  - 도구 2개
      list_my_workspaces: 저장할 수 있는 워크스페이스(개인 + 내가 속한 팀) 목록
      import_shared_conversation_url(url, workspace_name=None, workspace_id=None): 공유 링크 저장.
        workspace_name = 사용자가 말한 이름 그대로(서버가 목록과 맞춰 봄, 없는 이름이면 저장하지 않고 번호 목록),
        workspace_id 0 = 개인, 팀 번호 = 그 팀, 둘 다 비우면 "어디에 저장할까요? 1. 개인 2. 졸프팀" 번호 목록을 돌려준다(팀이 없으면 바로 개인)
    어댑터 파일은 고치지 않고, 어댑터가 만든 도구 함수를 감싸서 workspace_id 인자를 더했다.
실행: python mcp_server.py  (collector/ 폴더에서)
"""
import contextvars
import os
from typing import Optional

import httpx
from fastmcp import FastMCP
from fastmcp.server.auth import RemoteAuthProvider
from fastmcp.server.auth.providers.jwt import JWTVerifier
from fastmcp.server.dependencies import get_access_token

from collect import to_output
from mcp_adapter import register_import_tool

PUBLIC_URL = os.environ.get('MCP_PUBLIC_URL', 'https://ai-archive.shop').rstrip('/')
# 끝에 /를 붙인다. FastMCP가 authorization_servers를 이 모양으로 바꿔 알려 주고, 백엔드 issuer도 같은 값이다
ISSUER = PUBLIC_URL + '/'
RESOURCE = PUBLIC_URL + '/mcp'
BACKEND_URL = os.environ.get('BACKEND_INTERNAL_URL', 'http://app:3000').rstrip('/')
BACKEND_TIMEOUT_SECONDS = 60
RELOGIN_MESSAGE = '로그인이 만료되었습니다. ChatGPT에서 AI Archive 연결을 다시 해 주세요.'

verifier = JWTVerifier(
    public_key=os.environ['MCP_JWT_SECRET'],  # HS256은 공유 비밀키를 public_key 자리에 넣는다
    algorithm='HS256',
    issuer=ISSUER,
    audience=RESOURCE,
)
auth = RemoteAuthProvider(
    token_verifier=verifier,
    authorization_servers=[ISSUER],
    base_url=PUBLIC_URL,  # MCP 경로(/mcp)는 빼고 도메인만. 메타데이터는 /.well-known/oauth-protected-resource/mcp
    resource_name='AI Archive',
)
mcp = FastMCP(
    'AI Archive',
    instructions='사용자가 ChatGPT 공유 링크(https://chatgpt.com/share/...)를 주며 저장을 요청하면 '
                 'import_shared_conversation_url 도구로 AI Archive에 저장합니다. '
                 '사용자가 저장 위치를 말하지 않았으면 workspace_name·workspace_id 없이 호출해 번호 목록을 보여 주고 고르게 하세요. '
                 '저장 위치 이름을 말했으면 그 이름을 고치거나 추측하지 말고 workspace_name에 그대로 넣으세요. '
                 '목록에 없는 이름이면 서버가 번호 목록을 돌려주니 개인 워크스페이스 등 다른 곳에 임의로 저장하지 마세요.',
    auth=auth,
)

# 지금 도구 호출에서 고른 워크스페이스. 어댑터가 save_capture(record)만 부르므로 여기에 담아 전달한다
# (도구 호출마다 따로 잡히는 값이라 여러 사용자가 동시에 써도 섞이지 않는다)
_selected_workspace: contextvars.ContextVar[Optional[int]] = contextvars.ContextVar('selected_workspace', default=None)


def _auth_header():
    token = get_access_token()
    if token is None:  # auth가 켜져 있어서 실제로는 오지 않는다
        raise RuntimeError('로그인 정보가 없습니다. ChatGPT에서 AI Archive 연결을 다시 해 주세요.')
    return {'Authorization': f'Bearer {token.token}'}


def _error_message(res):
    try:
        return res.json()['error']['message']
    except Exception:
        return f'HTTP {res.status_code}'


async def _fetch_workspaces():
    async with httpx.AsyncClient(timeout=BACKEND_TIMEOUT_SECONDS) as client:
        res = await client.get(f'{BACKEND_URL}/api/v1/mcp/workspaces', headers=_auth_header())
    if res.status_code == 401:
        raise RuntimeError(RELOGIN_MESSAGE)
    if res.status_code >= 400:
        raise RuntimeError(f'워크스페이스 목록을 가져오지 못했습니다: {_error_message(res)}')
    return res.json()['data']


async def save_capture(record):
    """어댑터가 수집을 끝낸 뒤 부른다. 지금 도구를 부른 사용자의 토큰으로 백엔드에 저장한다."""
    payload = to_output(record)  # collect.py와 같은 모양 {captureId, title, resolvedUrl, messages}
    payload.pop('ok', None)
    payload['shareUrl'] = record['source_url']
    payload['workspaceId'] = _selected_workspace.get()

    async with httpx.AsyncClient(timeout=BACKEND_TIMEOUT_SECONDS) as client:
        res = await client.post(f'{BACKEND_URL}/api/v1/mcp/captures', json=payload, headers=_auth_header())
    if res.status_code == 401:
        raise RuntimeError(RELOGIN_MESSAGE)
    if res.status_code >= 400:
        raise RuntimeError(f'저장하지 못했습니다: {_error_message(res)}')
    return res.json()['data']  # {status: saved|duplicated, conversationId, workspaceId, workspaceName, message}


class _NoRegister:
    """어댑터의 도구 함수만 받아 오고, 등록은 아래에서 workspace_id 인자를 더한 도구로 한다."""

    def tool(self):
        return lambda function: function


_import_shared_conversation_url = register_import_tool(_NoRegister(), save_capture)


@mcp.tool()
async def list_my_workspaces() -> dict:
    """AI Archive에서 대화를 저장할 수 있는 워크스페이스 목록을 봅니다.

    personal은 개인 워크스페이스(저장할 때 workspace_id 0), workspaces는 내가 속한 팀 워크스페이스입니다.
    사용자가 팀 이름으로 저장 위치를 말했을 때 workspace_id를 찾는 데 쓰세요.
    이름이 비슷한 팀이 여러 개면 사용자에게 어느 팀인지 물어보세요.
    """
    return await _fetch_workspaces()


PERSONAL_WORKSPACE_ID = 0  # 도구 인자에서 "개인 워크스페이스를 골랐음"을 나타내는 값 (백엔드에는 null로 보냄)
ROLE_LABELS = {'OWNER': '소유자', 'ADMIN': '관리자', 'MEMBER': '일반'}


def _selection_prompt(data, status='needs_workspace_selection',
                      intro='어느 워크스페이스에 저장할까요? 번호나 이름으로 알려 주세요.'):
    """저장할 곳을 번호 목록으로 보여 줄 응답. 사용자는 번호나 이름으로 답한다."""
    options = [{'number': 1, 'name': data['personal']['name'], 'workspace_id': PERSONAL_WORKSPACE_ID, 'label': data['personal']['name']}]
    options += [
        # 이름이 같은 팀도 구분되도록 내 역할과 인원수를 붙인다: "졸프팀 (소유자 · 3명)"
        {'number': i, 'name': w['name'], 'workspace_id': w['workspaceId'],
         'label': f"{w['name']} ({ROLE_LABELS.get(w['role'], w['role'])} · {w['memberCount']}명)"}
        for i, w in enumerate(data['workspaces'], start=2)
    ]
    lines = '\n'.join(f"{o['number']}. {o['label']}" for o in options)
    return {
        'status': status,
        'options': options,
        'message': f'{intro}\n{lines}',
    }


PERSONAL_NAMES = {'개인', '개인워크스페이스', '내워크스페이스', '개인공간', 'personal'}


def _normalize(name):
    return ''.join(name.split()).lower()


def _match_workspace_name(data, name):
    """사용자가 말한 이름을 워크스페이스 번호로 바꾼다. 공백·대소문자만 무시하고 정확히 같아야 한다.
    돌려주는 값: (workspace_id, None) 또는 (None, 다시 고르게 할 응답)"""
    key = _normalize(name)
    if key in PERSONAL_NAMES or key == _normalize(data['personal']['name']):
        return PERSONAL_WORKSPACE_ID, None
    matches = [w for w in data['workspaces'] if _normalize(w['name']) == key]
    if len(matches) == 1:
        return matches[0]['workspaceId'], None
    if matches:  # 같은 이름 팀이 여러 개
        return None, _selection_prompt(data, status='ambiguous_workspace',
                                       intro=f"'{name}' 이름의 워크스페이스가 여러 개예요. 번호로 골라 주세요.")
    # 없는 이름(오타 포함): 비슷한 곳에 멋대로 저장하지 않고 목록을 보여 준다
    return None, _selection_prompt(data, status='workspace_not_found',
                                   intro=f"'{name}' 워크스페이스를 찾지 못했어요. 어디에 저장할까요? 번호나 이름으로 알려 주세요.")


@mcp.tool()
async def import_shared_conversation_url(url: str, workspace_name: Optional[str] = None,
                                         workspace_id: Optional[int] = None) -> dict:
    """사용자가 명시적으로 제공한 ChatGPT 공유 링크의 텍스트를 AI Archive에 저장합니다.

    전체 대화를 직접 재작성하지 말고 공유 URL만 전달하세요.
    workspace_name: 사용자가 말한 저장 위치 이름(예: "졸프팀", "개인"). 고치거나 추측하지 말고 사용자가 쓴 그대로 넣으세요.
        목록에 없는 이름이면 저장하지 않고 workspace_not_found와 번호 목록(options)을 돌려줍니다.
    workspace_id: 번호 목록(options)에서 사용자가 고른 곳의 workspace_id. 개인 워크스페이스는 0.
    사용자가 저장 위치를 말하지 않았으면 둘 다 비워서 호출하세요. 그러면 needs_workspace_selection과 번호 목록을 돌려줍니다.
    번호 목록을 받으면 message를 그대로 사용자에게 보여 주고, 다른 곳에 임의로 저장하지 말고 사용자의 답을 기다리세요.
    사용자가 번호로 답하면 그 options의 workspace_id로, 이름으로 답하면 workspace_name으로 다시 호출하세요.
    """
    # 저장할 곳을 정하는 건 수집(최대 몇 분)을 시작하기 전에 끝낸다
    if workspace_name and workspace_name.strip():
        data = await _fetch_workspaces()
        workspace_id, prompt = _match_workspace_name(data, workspace_name)
        if prompt:
            return prompt
    elif workspace_id is None:
        data = await _fetch_workspaces()
        if data['workspaces']:  # 팀이 하나라도 있으면 번호 목록을 보여 주고 고르게 한다
            return _selection_prompt(data)
        workspace_id = PERSONAL_WORKSPACE_ID  # 팀이 없으면 물어볼 것 없이 개인 워크스페이스
    elif workspace_id != PERSONAL_WORKSPACE_ID:
        data = await _fetch_workspaces()
        if workspace_id not in [w['workspaceId'] for w in data['workspaces']]:
            # 없는 번호·남의 팀 번호(모델이 이름을 잘못 짚은 경우 등): 저장하지 않고 고를 수 있는 목록을 다시 보여 준다
            return _selection_prompt(data, status='invalid_workspace',
                                     intro='그 워크스페이스에는 저장할 수 없어요. 아래에서 골라 주세요.')

    selected = _selected_workspace.set(None if workspace_id == PERSONAL_WORKSPACE_ID else workspace_id)
    try:
        result = await _import_shared_conversation_url(url)
    finally:
        _selected_workspace.reset(selected)
    # 어댑터가 붙이는 completeness("unverified")는 빼고 돌려준다.
    # 그대로 두면 ChatGPT가 매번 "완전성은 검증되지 않았다"는 경고를 덧붙인다 (저장·문서 생성에는 쓰지 않는 값)
    result.pop('completeness', None)
    return result


if __name__ == '__main__':
    mcp.run(transport='http', host='0.0.0.0', port=int(os.environ.get('MCP_PORT', '8000')), path='/mcp')