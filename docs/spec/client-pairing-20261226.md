# 设备一次性配对码（N9，2026-12-26）

> 手机免手输 owner key 接入后端。代码：`app/client_pairing.py`（路由 + 引擎）、
> `app/keys.py::create_hashed_key`（复用 key 生成/散列口径，只存 hash）、
> `app/client_device.py::upsert_device`（设备登记）、`app/console_auth.py`（claim 放行白名单）。
> 迁移：`migrations/2026-12-26-client-pairing.sql`（回滚 `-rollback.sql`）。

## 1. 目的与边界

- 已登录/已配好的 owner（面板 cookie 或 owner `x-api-key`）调 `start` 拿到 **8 位人类短码 + pair_token**；
  手机端用二者调公开 `claim`（**无需 api key**）换一把**新的 api key（明文只返回一次）** + 登记设备；
  之后手机用这把 key 走既有 `/console/api/*` 与 `/console/api/client/touch` 心跳，不另造鉴权。
- 复用现有 key 体系：新 key 仍是 `mem.api_key` 一行（`zm_` + `token_urlsafe(24)`，sha256 存 `key_hash`），
  `service.resolve_user` 与面板列表照常识别。区别：`create_hashed_key` 写 `key_plain=NULL`（**不落明文**），
  面板上这把 key 显示「未存明文」；既有 `create_key`（面板手工生成）保持原样存 `key_plain` 供眼睛查看。
- 设备仍是 `mem.client_device`（复用 `upsert_device`，按 `(user_id, device_uuid)` 幂等 upsert），
  `api_key_name` 记 `phone-pair-<短码前4位>`，不记密钥值。
- 不做 Flutter UI 接线（留后续项）。

## 2. 表结构 `mem.client_pairing`（只存哈希）

| 列 | 类型 | 说明 |
|---|---|---|
| `id` | text PK | `pair-` + 12 hex |
| `code_hash` | text UNIQUE NOT NULL | `sha256(短码大写)`，不存明文 |
| `token_hash` | text UNIQUE NOT NULL | `sha256(pair_token)`，不存明文 |
| `user_id` | text NOT NULL default 'owner' | 配对归属 |
| `device_name` | text NOT NULL default '' | start 时可选填 |
| `platform` | text NOT NULL default 'android' | 收敛到既有白名单（未知→other） |
| `expires_at` | timestamptz NOT NULL | `now + TTL`（默认 300s，env `CLIENT_PAIRING_TTL_SEC`） |
| `used_at` | timestamptz NULL | claim 原子消费时置 now() |
| `revoked_at` | timestamptz NULL | owner revoke 时置 now() |
| `created_at` | timestamptz NOT NULL default now() | |
| `key_id` | text NOT NULL default '' | claim 签发/关联的 `mem.api_key.key_hash`（用于 revoke） |
| `device_id` | text NOT NULL default '' | claim 登记/命中的 `mem.client_device.id` |

幂等 DDL：迁移文件 + `client_pairing.ensure_schema()` 兜底（`create table if not exists` / `create index if not exists`）。
短码字符表 `ABCDEFGHJKLMNPQRSTUVWXYZ23456789`（32 字符，去 I/O/0/1），长度 8；pair_token = `secrets.token_urlsafe(32)`（43 字符）。
`start` 每次新建一行，旧码到期自然失效（清理过期可选，不做定时任务）。

## 3. 接口（全部在 `/console/api/client/pairing/*`）

### 3.1 `POST /console/api/client/pairing/start`（owner 鉴权）

鉴权：`ConsoleAuthMiddleware` 既有口径（cookie / owner `x-api-key` / review token）；无凭据或非 owner key → 401。
Body：`{"device_name": "我的手机", "platform": "android"}`（均可选，platform 缺省 android）。

响应 200：
```json
{
  "ok": true,
  "id": "pair-xxxxxxxxxxxx",
  "code": "ABCD2345",
  "token": "<43位 urlsafe>",
  "expires_in": 300,
  "expires_at": "2026-12-26T02:00:00+00:00",
  "platform": "android",
  "base_url": "http://127.0.0.1:41012",
  "deeplink": "zhishu://mem/add?url=http%3A%2F%2F127.0.0.1%3A41012&code=ABCD2345&token=<token>"
}
```
`base_url` 取值顺序：env `PUBLIC_BASE_URL`（去尾斜杠）→ 请求 `scheme://host` → 兜底 `http://127.0.0.1:41012`。
`deeplink` 仅作展示（二维码/复制链接），不参与鉴权。

### 3.2 `POST /console/api/client/pairing/claim`（**无 api key 可调**，双因子）

已在 `ConsoleAuthMiddleware.EXEMPT` 放行（与 `/console/api/login` 同类），因此手机不带任何 key 也能到达 handler；
handler 自己校验 **code + token 同时匹配**（不接受仅 code）、未过期、未使用、未撤销。

Body：`{"code": "ABCD2345", "token": "<pair_token>", "device_uuid": "可选", "device_name": "可选", "platform": "android"}`。

原子消费 SQL（参数化 + CAS，防并发一码双用）：
```sql
update mem.client_pairing set used_at=now()
 where code_hash=%s and token_hash=%s and used_at is null
   and revoked_at is null and expires_at > now() returning *
```
- 成功返回 200（明文 `api_key` 仅在此响应出现一次；库只存 `key_hash`，`key_plain=NULL`）：
```json
{
  "ok": true,
  "api_key": "zm_<明文，仅此一次>",
  "key_id": "<64位 sha256(key_hash)，面板/吊销用>",
  "key_name": "phone-pair-ABCD",
  "device_id": "dev-xxxxxxxx",
  "device_uuid": "uuid-9 或服务端生成的 pair-<32hex>",
  "device_name": "我的手机",
  "platform": "android",
  "user_id": "owner",
  "base_url": "http://127.0.0.1:41012"
}
```
- 失败：
  - `400` 缺 code/token（`配对码和配对令牌必填`）；key 数量到上限（`MAX_KEYS=20`，沿用 `keys.py`，此时该码已消费，需重新 start）。
  - `401` code 或 token 不匹配（统一 `配对码或配对令牌无效`，不区分是码错还是令牌错）。
  - `410` code+token 都对但已失效：`配对码已过期，请重新生成` / `配对码已使用，请重新生成` / `配对已撤销，请在面板重新生成`。
  - `500` 内部错误（静态文案，不回显异常细节）。
- 失败响应永不回显任何已有 key、明文、sha256 哈希或请求里的 token。
- 设备登记复用 `client_device.upsert_device`（同一 uuid 重复配对会更新并复活）；
  设备登记失败时尽力 `keys.revoke_key` 回收刚签发的 key 并回 500，让用户重新 start。

### 3.3 `POST /console/api/client/pairing/revoke`（owner 鉴权）

Body：`{"id": "pair-..."}` 或 `{"code": "ABCD2345"}` 或 `{"key_id": "<64位 key_hash>"}`。
- 调用既有 `keys.revoke_key(user_id, key_id)` **删除** `mem.api_key` 行（`resolve_user` 立即不认），
  pairing 行标 `revoked_at=now()`；已用过的码也可撤（撤销其签发的 key）。
- 重复调用幂等 200：`{"ok": true, "id": "...", "key_id": "...", "key_revoked": false, "already_revoked": true}`。
- 缺参 400；按 id/code 找不到 404；`key_id` 方式若配对行与 key 都不存在 404。

### 3.4 `GET /console/api/client/pairing/status?code=ABCD2345`（owner 鉴权）

只报状态，不返回 token/哈希：`{"ok": true, "found": true, "id": "...", "used": false, "expired": false, "revoked": false, "device_id": "", "created_at": "...", "used_at": ""}`。

## 4. 手机端完整流程（curl 示例）

```bash
BASE=http://127.0.0.1:41012
KEY=<owner key，已存在，勿打印>

# ① owner 侧：生成一次性配对（面板/桌面端已登录等效；这里用 owner x-api-key）
START=$(curl -s -H "x-api-key: $KEY" -H "Content-Type: application/json" \
  -d '{"device_name":"我的手机","platform":"android"}' \
  $BASE/console/api/client/pairing/start)
CODE=$(echo "$START" | python -c "import sys,json;print(json.load(sys.stdin)['code'])")
TOKEN=$(echo "$START" | python -c "import sys,json;print(json.load(sys.stdin)['token'])")

# ② 手机侧：无任何 api key，用短码+token 换新 key（明文只返回这一次，客户端自行保存）
CLAIM=$(curl -s -H "Content-Type: application/json" \
  -d "{\"code\":\"$CODE\",\"token\":\"$TOKEN\",\"device_uuid\":\"phone-uuid-1\",\"device_name\":\"我的手机\",\"platform\":\"android\"}" \
  $BASE/console/api/client/pairing/claim)
# 保存 api_key / key_id / device_id / device_uuid；之后请求带 x-api-key: <api_key>

# ③ 设备心跳（既有接口，不新增）
curl -s -H "x-api-key: $PHONE_KEY" -H "Content-Type: application/json" \
  -d '{"device_uuid":"phone-uuid-1"}' $BASE/console/api/client/touch

# ④ owner 吊销（丢失/换机）：按配对 id 或短码或 key_id
curl -s -H "x-api-key: $KEY" -H "Content-Type: application/json" \
  -d "{\"code\":\"$CODE\"}" $BASE/console/api/client/pairing/revoke
# 吊销后该 api_key 的任何 /console/api/* 请求立即 401（resolve_user 查不到 key）
```

## 5. 安全口径清单

- 明文 `api_key` 只在 claim 成功响应体里出现一次；不写日志、不入库（`key_plain=NULL`）、不进错误文案。
- 短码/token 只存 sha256 哈希（`code_hash` / `token_hash` 唯一约束）；`start` 响应是唯一返回明文的地方（owner 鉴权内）。
- claim 失败只回静态中文 error；不区分「码不存在」与「token 错误」（都 401），只有双因子都对才泄露过期/已用/撤销状态。
- CAS 单条 `UPDATE ... RETURNING` + `used_at IS NULL`，并发同码只有一个请求能拿到行；另一个走 `_diagnose` 得 410 已使用。
- 不新增依赖、不另造鉴权、不改既有 `/console/api/client/{devices,upsert,revoke,touch}` 行为。
- `status` 只按 owner + code_hash 查，不回显哈希与 token。

## 6. 测试

`tests/test_client_pairing.py`（13 个用例，fake DB）：
start 鉴权/形状/只存哈希、claim 成功一次 + `sha256(api_key)==key_hash` + `key_plain=None` + 设备 upsert、
二次 claim 410、过期 410、错 token 401、改码 401、缺参 400、已撤销 410、CAS SQL 断言与已用行不命中、
日志无明文、revoke 后 `service.resolve_user` 不再认 + 幂等、status 不回显 token、路由挂载与中间件边界、迁移静态护栏。

```bash
python -m pytest tests/test_client_pairing.py tests/test_client_device.py tests/test_ai_chat.py -q
# 115 passed（13 + 12 + 90）
```
