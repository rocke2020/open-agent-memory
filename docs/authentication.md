# OAM authentication modes

[Documentation](README.md) · [简体中文](zh/authentication.md)

## Overview

Choose a mode based on who may select a memory collection. A tenant is a group of users managed together. Each user has a separate collection within that tenant.

| Who connects to OAM? | Effective mode | Who can open a collection? |
| --- | --- | --- |
| Only you, on a trusted local machine | `none` | Anyone who can reach OAM can list, read and change collections in the default tenant. |
| A trusted application that signs users in | `shared_key` | The application can use the tenant's root key to select any user in that tenant. A personal key still works only for its own user. |
| Individual users or their agents | `api_key` | Each client needs the matching user ID and personal key. The root key manages users and credentials but cannot read personal content directly. |

## 1. Check a running server

`GET /v1/capabilities` requires no key. Use the address your client connects to and read the top-level `auth_mode` field with `curl` and `jq`.

```bash
OAM_BASE_URL=http://127.0.0.1:17333
curl -fsS "$OAM_BASE_URL/v1/capabilities" | jq -er '.auth_mode'
```

Consider `GET /v1/users/lin/resources`. In `none`, the path alone selects Lin's collection. In `shared_key`, a root key selects the tenant and the path selects Lin. In `api_key`, the request requires a personal key for Lin. Changing `lin` to `sam` never gives Lin's key access to Sam's data.

## 2. Configure the server

OAM combines the YAML setting `auth.mode` with the credentials stored in PostgreSQL at startup. The supported YAML values are `standalone`, `api_key` and `null`. OAM rejects `none` and `shared_key` in YAML.

| `auth.mode` | Fresh database without a root key | Database with an active root key |
| --- | --- | --- |
| `standalone` (standalone image) | `none` | `shared_key` |
| `api_key` (standard image and Compose) | Requires a root key before the API can start | `api_key` |
| `null` (source checkout default) | `none`, loopback bind only | `api_key` |

Omitting `auth.mode` in an override inherits the image or checkout default. For a fresh, keyless [standalone installation](../deploy/docker/README.md#5-run-the-standalone-image), keep the default `standalone` setting and leave both `OAM_ROOT_API_KEY` and `OAM_BOOTSTRAP_OUTPUT` unset. Publish the Docker port on loopback with `-p 127.0.0.1:17333:17333`. Anyone with access to that port can act as any user in the default tenant.

To require personal keys on the standalone image, add the following setting to your operator YAML. With bundled embeddings, start from a copy of [embedding.yaml](../deploy/standalone/embedding.yaml) to preserve the model settings. Mount the updated file in the container and set `OAM_CONFIG` to its path inside the container.

```yaml
auth:
  mode: api_key
```

For either keyed mode, supply `OAM_ROOT_API_KEY` to `oam migrate` and restart the API. The standalone container runs migration at startup. Recreate it with the updated environment and the same data volume to protect existing keyless collections. For a manual migration, you can instead set `OAM_BOOTSTRAP_OUTPUT` to a new private file path to receive a generated root key. Choose one method and leave the other variable unset.

Removing the environment variable leaves a keyed database protected. Replacing its value does not rotate the stored key. A mismatched key, interrupted setup or a keyed database without an active root prevents startup. See [bootstrap and recovery](operations.md#3-bootstrap-and-credentials).

### Runtime row-level security

`database.require_rls` defaults to `false` in all three authentication modes. This allows application-only isolation, including a dedicated deployment that uses the same PostgreSQL administrator login for migration, API, worker queue and worker content. The runtime role determines whether PostgreSQL applies its installed row-level security (RLS) policies. OAM scopes API requests and worker jobs by their authorized tenant and user in either case.

Set `database.require_rls: true` to require forced RLS on API and worker-content connections. Use a separate migration login and a non-owner, `NOSUPERUSER NOBYPASSRLS` runtime login. The API and worker report effective RLS coverage at startup and refuse to start if the requirement is unmet.

### Separate Inspector sign-in

In `shared_key` mode, a separate web key lets trusted people use Memory Inspector across **all existing collections in one tenant**. They can list collections, recall memories and edit or delete content within each user's grants. The current source build also lets them create an empty collection with **New collection**. This action is unavailable in the v0.3.12 release. Ordinary web session writes to unknown IDs still fail. The web key cannot issue credentials, change grants or administer the deployment. For API access limited to one user, issue a personal key.

1. Keep the tenant's active `OAM_ROOT_API_KEY` on the server. The API uses it to identify the tenant and check that its administrator is still active. Generate a separate `OAM_WEB_ACCESS_KEY` with `openssl rand -hex 24`. Use a long random value on one line. Leading and trailing spaces count. The JSON login request limit is 100 MiB. Reusing an active API or operator key prevents startup.
2. Set both variables in the standalone container's private environment file and recreate the container with the same volume. For a manual deployment, supply both to each API replica. Cookies are shared across ports on a hostname. Use a dedicated HTTPS hostname outside loopback. For local use, make sure every service that can receive the cookie is trusted. Have the gateway overwrite client-supplied `X-Forwarded-Proto` with the original scheme. The first value determines the Secure flag, falling back to the request scheme when absent.
3. Check `GET /v1/capabilities` for `auth_mode` equal to `shared_key` and `features.inspector_web_login` equal to `true`. If the flag is missing, the running build does not advertise this feature. Open `/ui/`, enter the **Web access key** and choose **Unlock collections**.

Inspector exchanges the web key for a signed, HttpOnly cookie valid for 24 hours with `SameSite=Lax` and `Path=/`. Requests to collection routes use this cookie automatically unless they include an Authorization header. While the session is active, reloading `/ui/` restores the collection picker. Reloading `/ui/<user_id>` reopens that collection if it is available. **Sign out** clears the browser cookie. Rotating the web key and restarting every API replica invalidates outstanding sessions. The web key cannot authenticate bearer requests. Leave it unset to keep the shared API key prompt. In `shared_key` mode, Inspector offers only the configured collection unlock form. If Inspector cannot load the server’s capabilities, select **Retry** to reload the page. Personal keys still work for user-scoped API requests.

## 3. Connect an agent or application

Send the user ID in the request path or body, as required by the route. For keyed requests, send `Authorization: Bearer <key>`. OAM ignores `X-OAM-Tenant`, `X-OAM-User` and `X-OAM-Role`.

- **Keyless local use** — Omit the authorization header. The first accepted conversation or Resource creates the collection. Recall alone returns `404 UserUnavailable` for an unknown user.
- **Trusted application** — Keep the shared root key on the server. Authenticate the caller and derive the authorized `user_id` from their session. For example, if Lin signs in, reject a request to read Sam's collection before sending it to OAM. A shared root key also allows the first accepted conversation or Resource to create a collection.
- **Personal agent** — In either keyed mode, give the agent its user ID and a personal key. [Memory Inspector](memory-web-ui.md#2-connect-to-your-memory) offers personal sign-in only in `api_key` mode.

To issue a personal key, a tenant administrator sends one of these requests with `Authorization: Bearer <root-key>` and `Content-Type: application/json`. Save the returned `secret` securely. OAM returns it only once.

| User | Request | JSON body |
| --- | --- | --- |
| New user | `POST /v1/users` | `{"user_id":"lin"}` |
| Existing user, including one created by a keyless write | `POST /v1/credentials` | `{"user_id":"lin"}` |

In both keyed modes, the root key can list users with `GET /v1/users`, create users and issue credentials. An administrator who issues a personal key can use it as that user. The separate `OAM_OPERATOR_API_KEY` is for deployment settings and monitoring. It cannot open collections.

## 4. Verify collection access

Use an existing collection with a known document. In either keyed mode, run this in the same Bash session, replacing `lin` with the user ID you want to check. Enter that user's personal key at the prompt.

```bash
(
  set -eo pipefail
  read -rs -p 'User key: ' user_key
  printf '\n'
  printf 'Authorization: Bearer %s\n' "$user_key" |
    curl -fsS -H @- "$OAM_BASE_URL/v1/users/lin/resources" |
    jq -e '{titles: [.items[].title], next_after}'
)
```

In `none`, run `curl -fsS "$OAM_BASE_URL/v1/users/lin/resources" | jq -e '{titles: [.items[].title], next_after}'` without a key. Look for the expected title. If `next_after` has a value, pass it as the `after` query parameter to read the next page.

| Response | What to check |
| --- | --- |
| `401` on a keyed request | Check the bearer header and whether the key is active. |
| `403` on `GET /v1/users` | A user key cannot list the tenant's directory. Use the user's own collection route. |
| `404` on a collection request | Check the user ID, tenant and key. OAM can hide a collection from an unauthorized caller, even when it exists. |
| `503 CapabilityUnavailable` on `POST /v1/users` in `none` | Skip user administration and send the first conversation or Resource. |

See the [HTTP quickstart](quickstart.md) for a complete retain and recall example and [API administration](api.md#2-administration) for credential issuance and revocation.
