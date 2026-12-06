"""Explicit bounded owner-token cloud enumeration into OAM's opt-in ZIP."""

import json
from io import BytesIO
from urllib.parse import quote, urlsplit
from zipfile import ZIP_DEFLATED, ZipFile

from cloud_budget import AcquisitionBudget, read_response
from cloud_import import ImportFailure, Snapshot, fetch_feishu, provenance, source_parts

CLOUD_ZIP_TYPE = "application/vnd.oam.cloud-collection+zip"


def fetch_collection(
    url,
    user_token,
    *,
    client,
    provider="feishu",
    include_descendants=False,
    max_nodes=100,
    max_depth=3,
    budget=None,
):
    budget = budget or AcquisitionBudget()
    kind, token = source_parts(url, provider)
    if kind not in {"wiki", "folder"}:
        raise ImportFailure("collection source must be an explicit Wiki node or Drive folder")
    if kind == "wiki" and not include_descendants:
        raise ImportFailure("Wiki collection requires --include-descendants")
    if not 1 <= max_nodes <= 1000 or not 0 <= max_depth <= 10:
        raise ImportFailure("invalid cloud enumeration bounds")
    origin = "https://open.feishu.cn" if provider == "feishu" else "https://open.larksuite.com"
    public_origin = "https://" + urlsplit(url).netloc

    def get(path, **params):
        response = read_response(
            client,
            "GET",
            origin + "/open-apis/" + path,
            params=params,
            headers={"Authorization": "Bearer " + user_token},
            budget=budget,
        )
        if response.status_code != 200:
            raise ImportFailure("cloud enumeration denied")
        payload = response.json()
        if payload.get("code") != 0 or not isinstance(payload.get("data"), dict):
            raise ImportFailure("cloud enumeration denied")
        return payload["data"]

    manifest = []
    files = []
    seen = set()
    queue = [(kind, token, 0)]
    root_node = get("wiki/v2/spaces/get_node", token=token)["node"] if kind == "wiki" else None
    space_id = root_node["space_id"] if root_node else None

    def entry(object_id, source_url, outcome, error=None):
        result = {
            "key": object_id,
            "cloud_source": provenance(provider, source_url, object_id),
            "outcome": outcome,
        }
        if error:
            result["error"] = error
        return result

    if root_node:
        object_id = root_node["obj_token"]
        seen.add(object_id)
        try:
            snapshot = fetch_feishu(
                url, user_token, client=client, provider=provider, native_blocks=True, budget=budget
            )
        except ImportFailure:
            manifest.append(entry(object_id, url, "unsupported", "root_export_required"))
        else:
            path = "children/0000" + __import__("pathlib").Path(snapshot.filename).suffix
            child = entry(object_id, url, "pending")
            child["file"] = path
            child["cloud_source"] = snapshot.cloud_source
            manifest.append(child)
            files.append((path, snapshot.content))
    node_objects = {token: (root_node["obj_token"] if root_node else token, url)}

    def replace_outcome(object_id, source_url, outcome, error):
        previous = next((item for item in manifest if item["key"] == object_id), None)
        if previous is not None:
            old_file = previous.get("file")
            manifest.remove(previous)
            files[:] = [(path, content) for path, content in files if path != old_file]
        manifest.append(entry(object_id, source_url, outcome, error))

    while queue:
        current_kind, current, depth = queue.pop(0)
        page_token = None
        page_tokens = set()
        while True:
            params = {"page_size": 50}
            if page_token:
                params["page_token"] = page_token
            try:
                if current_kind == "wiki":
                    params["parent_node_token"] = current
                    data = get(f"wiki/v2/spaces/{quote(space_id, safe='')}/nodes", **params)
                    members = data["items"]
                else:
                    params["folder_token"] = current
                    data = get("drive/v1/files", **params)
                    members = data["files"]
            except ImportFailure:
                if depth == 0:
                    raise
                object_id, source_url = node_objects[current]
                replace_outcome(object_id, source_url, "denied", "enumeration_denied")
                break
            budget.consume_items(len(members))
            for item in members:
                member_kind = item["obj_type"] if current_kind == "wiki" else item["type"]
                member_token = item["obj_token"] if current_kind == "wiki" else item["token"]
                if member_token in seen:
                    continue
                member_url = public_origin + "/" + member_kind + "/" + member_token
                if len(seen) >= max_nodes:
                    manifest.append(entry(member_token, member_url, "limited", "node_limit"))
                    break
                seen.add(member_token)
                node_token = item.get("node_token", member_token)
                has_children = item.get("has_child", False) or member_kind == "folder"
                if has_children:
                    if depth >= max_depth:
                        manifest.append(entry(member_token, member_url, "limited", "depth_limit"))
                        continue
                    else:
                        node_objects[node_token] = (member_token, member_url)
                        queue.append(
                            ("wiki" if current_kind == "wiki" else "folder", node_token, depth + 1)
                        )
                if member_kind == "folder":
                    continue
                try:
                    snapshot = fetch_feishu(
                        member_url,
                        user_token,
                        client=client,
                        provider=provider,
                        native_blocks=True,
                        budget=budget,
                        filename=item.get("name") if member_kind == "file" else None,
                    )
                except ImportFailure:
                    # Provider bodies never enter durable client reports.
                    unsupported = member_kind not in {
                        "doc",
                        "docs",
                        "docx",
                        "sheet",
                        "sheets",
                        "bitable",
                        "base",
                        "file",
                    }
                    manifest.append(
                        entry(
                            member_token,
                            member_url,
                            "unsupported" if unsupported else "denied",
                            "unsupported_type" if unsupported else "fetch_denied",
                        )
                    )
                    continue
                path = (
                    f"children/{len(seen):04d}"
                    + __import__("pathlib").Path(snapshot.filename).suffix
                )
                child = entry(member_token, member_url, "pending")
                child["file"] = path
                child["cloud_source"] = snapshot.cloud_source
                manifest.append(child)
                files.append((path, snapshot.content))
            if len(seen) >= max_nodes or not data.get("has_more"):
                if len(seen) >= max_nodes and data.get("has_more"):
                    object_id, source_url = node_objects[current]
                    replace_outcome(object_id, source_url, "limited", "node_limit")
                break
            page_token = data.get("page_token") or data.get("next_page_token")
            if not page_token or page_token in page_tokens:
                raise ImportFailure("invalid cloud enumeration pagination")
            page_tokens.add(page_token)
        if len(seen) >= max_nodes:
            for _, queued, _ in queue:
                object_id, source_url = node_objects[queued]
                replace_outcome(object_id, source_url, "limited", "node_limit")
            break
    stream = BytesIO()
    with ZipFile(stream, "w", compression=ZIP_DEFLATED) as archive:
        for path, content in files:
            archive.writestr(path, content)
        archive.writestr("oam-collection.json", json.dumps({"version": 1, "children": manifest}))
    return Snapshot(
        stream.getvalue(), "collection.zip", CLOUD_ZIP_TYPE, provenance(provider, url, token)
    )
