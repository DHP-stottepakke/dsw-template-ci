#!/usr/bin/env python3
"""Release path: publish the uploaded template draft and export its bundle.

1. Check the release tag against template.json version (optional leading 'v').
2. Publish the draft: PUT /document-template-drafts/{uuid} with phase
   ReleasedDocumentTemplatePhase (what the DSW UI does). Fallback: delete the
   draft and import the dsw-tdk package via POST /document-templates/bundle.
3. Export: GET /document-templates/{uuid}/bundle -> presigned URL -> download.

Configuration comes from environment variables (see action.yml).
Standard library only.
"""
from __future__ import annotations

import io
import json
import os
import pathlib
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile

DRAFT_CHANGE_KEYS = ('name', 'id', 'version', 'description', 'readme', 'license',
                     'allowedPackages', 'language', 'formats')


def log(msg: str) -> None:
    print(msg, flush=True)


def fail(msg: str) -> None:
    print(f'::error::{msg}', flush=True)
    sys.exit(1)


class Dsw:
    def __init__(self, api_url: str, token: str):
        self.api_url = api_url.rstrip('/')
        self.token = token

    def request(self, method: str, endpoint: str, *, params: dict | None = None,
                json_body=None, data: bytes | None = None,
                content_type: str | None = None) -> tuple[int, bytes]:
        url = f'{self.api_url}{endpoint}'
        if params:
            url += '?' + urllib.parse.urlencode(params)
        headers = {'Authorization': f'Bearer {self.token}'}
        if json_body is not None:
            data = json.dumps(json_body).encode()
            content_type = 'application/json'
        if content_type:
            headers['Content-Type'] = content_type
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=300) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors='replace')[:2000]
            raise RuntimeError(f'{method} {endpoint}: HTTP {e.code}: {detail}') from e

    def get_json(self, endpoint: str, params: dict | None = None):
        return json.loads(self.request('GET', endpoint, params=params)[1])

    def find_uuid(self, endpoint: str, key: str, tid: str, version: str) -> str | None:
        body = self.get_json(endpoint, {'q': tid, 'size': 1000, 'page': 0})
        for item in body.get('_embedded', {}).get(key, []):
            if item.get('id') == tid and item.get('version') == version:
                return item.get('uuid')
        return None


def publish_via_phase(dsw: Dsw, draft_uuid: str) -> None:
    draft = dsw.get_json(f'/document-template-drafts/{draft_uuid}')
    change = {k: draft.get(k) for k in DRAFT_CHANGE_KEYS}
    change['readme'] = change.get('readme') or ''
    change['phase'] = 'ReleasedDocumentTemplatePhase'
    dsw.request('PUT', f'/document-template-drafts/{draft_uuid}', json_body=change)


def publish_via_bundle(dsw: Dsw, draft_uuid: str | None, package: pathlib.Path) -> None:
    if draft_uuid:
        dsw.request('DELETE', f'/document-template-drafts/{draft_uuid}')
    boundary = uuid.uuid4().hex
    body = b''.join([
        f'--{boundary}\r\n'.encode(),
        f'Content-Disposition: form-data; name="file"; filename="{package.name}"\r\n'.encode(),
        b'Content-Type: application/zip\r\n\r\n',
        package.read_bytes(),
        f'\r\n--{boundary}--\r\n'.encode(),
    ])
    dsw.request('POST', '/document-templates/bundle', params={'tenant': 'true'}, data=body,
                content_type=f'multipart/form-data; boundary={boundary}')


def main() -> None:
    env = os.environ
    api_url, token = env.get('DSW_API_URL', ''), env.get('DSW_API_KEY', '')
    if not api_url or not token:
        fail('DSW_API_URL and DSW_API_KEY must be set (run the dsw-up action first)')
    template_dir = pathlib.Path(env.get('TEMPLATE_DIR', '.'))
    package = pathlib.Path(env['PACKAGE'])
    out_dir = pathlib.Path(env.get('OUTPUT_DIR') or pathlib.Path(env.get('RUNNER_TEMP', '.')) / 'export')
    tag = env.get('RELEASE_TAG', '').strip()

    meta = json.loads((template_dir / 'template.json').read_text(encoding='utf-8'))
    tid, version = meta['id'], meta['version']

    if not tag:
        fail('No release tag (not a release event and no release-tag input given)')
    if tag.removeprefix('v') != version:
        fail(f'Release tag {tag} does not match template.json version {version}')
    log(f'Release tag {tag} matches template version {version}')

    dsw = Dsw(api_url, token)
    draft_uuid = dsw.find_uuid('/document-template-drafts', 'documentTemplateDrafts', tid, version)
    if not draft_uuid:
        fail(f'Draft {tid}:{version} not found in DSW')

    try:
        publish_via_phase(dsw, draft_uuid)
        log(f'Published {tid}:{version} by switching the draft phase to Released')
    except RuntimeError as e:
        # Reported as an error (not a warning) so the root cause stays visible even if
        # the fallback fails too. The fallback has to delete the draft first, because
        # importing a bundle with the same <id>:<version> as the draft would clash.
        print(f'::error::Publishing via draft phase failed: {e}', flush=True)
        log('Falling back to: delete draft, then import the dsw-tdk package as a released template')
        try:
            publish_via_bundle(dsw, draft_uuid, package)
        except RuntimeError as e2:
            fail(f'Publishing via bundle import failed too (the draft has been deleted): {e2}. '
                 f'First error (draft phase): {e}')
        log(f'Published {tid}:{version} by importing {package.name}')

    template_uuid = dsw.find_uuid('/document-templates', 'documentTemplates', tid, version)
    if not template_uuid:
        fail(f'Released template {tid}:{version} not found in DSW after publishing')

    descriptor = dsw.get_json(f'/document-templates/{template_uuid}/bundle')
    url = descriptor.get('url')
    if not isinstance(url, str):
        fail(f'Bundle endpoint returned no URL: {descriptor}')
    try:
        with urllib.request.urlopen(url, timeout=300) as resp:
            content = resp.read()
    except OSError as e:
        fail(f'Could not download bundle from presigned URL: {e}')

    try:
        names = zipfile.ZipFile(io.BytesIO(content)).namelist()
    except zipfile.BadZipFile:
        fail('Exported bundle is not a ZIP file')
    log(f'Exported bundle has {len(names)} entries')

    out_dir.mkdir(parents=True, exist_ok=True)
    bundle = out_dir / f'{tid}-{version}.zip'
    bundle.write_bytes(content)
    log(f'Wrote {bundle} ({len(content)} bytes)')
    with open(env['GITHUB_OUTPUT'], 'a', encoding='utf-8') as fh:
        fh.write(f'bundle={bundle}\n')
        fh.write(f'template-uuid={template_uuid}\n')


if __name__ == '__main__':
    main()
