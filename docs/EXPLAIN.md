# CSE474 Distributed File Storage — شرح المشروع (بالمصري)

ملف بيتحدّث بعد كل Task عشان يلخص اللي اتبنى، بيشتغل إزاي، وأهم الأسئلة اللي ممكن تيجي في المناقشة.

---

## T1 — الهيكل الأساسي (Skeleton)

### إيه اللي اتبنى؟
- عملنا هيكل الـ repo بتاع الـ 5 microservices جوه `services/`:
  - `auth`, `metadata`, `storage-node`, `node-registry`, `replication`
- كل خدمة عندها `Dockerfile` و `requirements.txt` و `app/` و `tests/` مستقلين بحيث كل خدمة تقدر تتبني لوحدها (`docker build services/<name>`).
- عملنا `.gitignore` و `.env.example` عشان منعملش commit لأي secrets حقيقية.
- عملنا قالب مشترك `templates/service_common.py` وسكربت `scripts/sync_common.py` بينسخه جوه كل خدمة في `app/common.py`. القالب ده فيه:
  - شكل الـ JSON response الموحّد بالظبط زي الـ spec (`success`, `data`/`error`, `meta` فيها `service` و `request_id`).
  - Middleware للـ `X-Request-ID` (بياخد الـ header لو جاي من خدمة تانية، أو يعمل UUID جديد، وبيرجّعه في الـ response).
  - JSON structured logging على `stdout` (سهل تتقري بأي log collector).
  - 3 endpoints أساسيين في كل خدمة:
    - `GET /health` (liveness: دايمًا بيرجّع 200 طول ما العملية شغالة).
    - `GET /ready` (readiness: بيشغّل `readiness_checks` على الـ dependencies؛ لو واحدة فشلت بيرجّع `503` بالـ error envelope الموحّد).
    - `GET /metrics` (Prometheus text exposition format: عدّاد requests، عدّاد errors، و histogram للـ latency).
  - Exception handlers موحّدة لكل الأخطاء (`AppError`, `HTTPException`, `RequestValidationError`, وأي `Exception` غير متوقعة).

### بيشتغل إزاي؟
كل خدمة بتعمل `create_service_app(service_name, readiness_checks=...)`. لما أي request يدخل:
1. الـ middleware بيولّد أو يقرأ `request_id`.
2. بينفّذ الـ route، وبعدين بيحسب الوقت (`duration_ms`).
3. بيسجّل metric جوه `MetricsRegistry` ويكتب سطر JSON log واحد على `stdout`.
4. لو حصل أي error، الـ handler بيرجّع نفس شكل الـ JSON envelope عشان الكلاينت أو الخدمات التانية متلاقيش أشكال مختلفة.

### أسئلة مناقشة متوقعة وإجاباتها
1. **س: ليه فرّقتوا بين `/health` و `/ready`؟**
   - **ج:** `/health` (Liveness) بيقول للـ Kubernetes إن البروسيس لسه حي ومش مهنج؛ لو فشل يعمل Restart للـ pod. أما `/ready` (Readiness) بيقول إن الخدمة جاهزة تستقبل traffic (مثلاً قاعدة البيانات شغالة)؛ لو فشل، K8s بيشيل الـ pod من الـ load balancer من غير ما يقتله ويعمله restart كل شوية.
2. **س: ليه نسختوا `common.py` جوه كل خدمة بدل ما تعملوا import من فولدر مشترك برّه؟**
   - **ج:** الـ spec بيقول إن كل خدمة لازم تكون مستقلة تمامًا وتتبني لوحدها. لو عملنا import من برّه فولدر الخدمة، أمر `docker build services/<name>` هيفشل أو هيحتاج context أكبر. النسخ عبر `scripts/sync_common.py` بيحافظ على التوحيد مع استقلالية كل build.
3. **س: ليه `/metrics` مش بنفس الـ JSON envelope اللي في باقي الـ API؟**
   - **ج:** لأن Prometheus بيفهم صيغة `text/plain; version=0.0.4` (exposition format) بس، مش JSON. ده معيار أساسي في Observability.
4. **س: إيه فايدة الـ `request_id` في Distributed System؟**
   - **ج:** لما طلب واحد يعدّي على `metadata` -> `replication` -> `storage-node`، وجود نفس الـ `X-Request-ID` في كل الـ logs والـ responses بيخلينا نتتبّع الطلب (request tracing) بسهولة لو حصل بطء أو error.
5. **س: ليه استخدمتوا `MetricsRegistry` داخلي بدل مكتبة خارجية في T1؟**
   - **ج:** بيطلّع نفس الـ Prometheus format القياسي من غير أي dependencies زيادة في البداية، و thread-safe بـ `threading.Lock`، وسهل نضيف عليه custom gauges بعدين (زي عدد الـ UP nodes والـ replication tasks).

---

## T2 — خدمة الهوية والصلاحيات (Auth Service)

### إيه اللي اتبنى؟
- قاعدة بيانات خاصة بخدمة Auth فيها جدولين مطابقين للـ spec:
  - `users(id, name, email UNIQUE, password_hash, role, created_at)` مع `CHECK (role IN ('user','admin'))`.
  - `refresh_tokens(id, user_id FK, token_hash UNIQUE, expires_at)` مع `ON DELETE CASCADE`.
- Endpoints كاملة:
  - `POST /auth/register`: يسجّل مستخدم جديد، يعمل hash للباسورد بـ `bcrypt`، ويرجّع `user_id` و `token` (JWT) و `refresh_token`.
  - `POST /auth/login`: يتحقق من الإيميل والباسورد بـ `bcrypt.checkpw` ويرجّع session جديدة.
  - `POST /auth/refresh`: يعمل **rotation** للـ refresh token جوه transaction بقفل صف (`SELECT ... FOR UPDATE` على Postgres) بحيث التوكن القديم يتلغي فورًا.
  - `GET /auth/verify`: يتحقق من `Authorization: Bearer <jwt>` ويرجّع `user_id`, `email`, `role`.
- `/ready` دلوقتي بيتحقق فعليًا من الداتابيز بـ `SELECT 1`.

### بيشتغل إزاي؟
- الباسوردات بتتخزّن `bcrypt` hashed مع random salt.
- الـ refresh token العشوائي (عالي العشوائية 48 bytes) بيتخزّن في الداتابيز كـ SHA-256 hash بس؛ فلو حد سرق الداتابيز ميقدرش يستخدمه.
- الـ access token عبارة عن JWT موقّع بـ `HS256` ومدة صلاحيته قصيرة (`ACCESS_TOKEN_EXPIRE_MINUTES`).

### أسئلة مناقشة متوقعة وإجاباتها
1. **س: ليه استخدمتوا `bcrypt` للباسورد لكن SHA-256 للـ refresh token؟**
   - **ج:** الباسوردات قصيرة وممكن تتخمن (brute-force)، فبنحتاج خوارزمية بطيئة متعمدة زي `bcrypt`. أما الـ refresh token فمولّد عشوائيًا بـ `secrets.token_urlsafe(48)` (حوالي 384 بت إنتروبي)، فـ SHA-256 آمن ضد التخمين وبيسمح بالبحث السريع بالـ index من غير ما نلف على كل الصفوف.
2. **س: إيه فايدة الـ Refresh Token Rotation مع `FOR UPDATE`؟**
   - **ج:** لما العميل يجدد التوكن، القديم بيتحذف وجديد بيتكريت في نفس الـ transaction. ومع `replicas = 2`، `FOR UPDATE` بيمنع إن طلبين متزامنين بنفس التوكن ينجحوا مرتين.
3. **س: ليه رسالة الخطأ في `login` عامة (`Invalid email or password`)؟**
   - **ج:** عشان نمنع User Enumeration — المهاجم ميعرفش الإيميل موجود في النظام ولا لأ.

---

## T3 — خدمة تسجيل العقد واكتشاف الأعطال (Node Registry)

### إيه اللي اتبنى؟
- جدول `nodes(id, name UNIQUE, base_url, last_seen, status, used_bytes, notification_pending, notified_at)`.
- الـ Endpoints:
  - `POST /nodes/register`: **idempotent** — لو الـ node مسجلة قبل كده بيحدّث بياناتها ويرجعها `UP` بدل ما يعمل duplicate.
  - `POST /nodes/{id}/heartbeat`: يقبل الـ `id` الرقمي أو الاسم (زي `storage-0`)، ويحدّث `last_seen` و `used_bytes`.
  - `GET /nodes?status=UP|DOWN`: يرجّع قايمة العقد حسب الحالة.
- كلها محمية بـ `X-Service-Token` (لما `INTERNAL_SERVICE_TOKEN` يكون متظبط).
- **Failure Detector** شغال في الخلفية كل `FAILURE_CHECK_INTERVAL_SECONDS` (5s):
  - أي node عدّى عليها `NODE_DOWN_TIMEOUT_SECONDS` (15s) من غير heartbeat بتتحوّل `DOWN` وبيتعلم عليها `notification_pending = true`.
  - بيبعت `POST /replication/node-down`؛ لو فشل، بيفضل `notification_pending = true` وبيحاول تاني في الدورة اللي بعدها.
  - على PostgreSQL بيستخدم `FOR UPDATE SKIP LOCKED` عشان لو شغال 2 replicas ميبعتوش نفس الإشعار مرتين.
- أضفنا gauges في `/metrics`: `storage_nodes_up` و `storage_nodes_down`.

### أسئلة مناقشة متوقعة وإجاباتها
1. **س: ليه `POST /nodes/register` لازم يكون idempotent؟**
   - **ج:** لما pod للـ Storage Node يعمل restart أو الشبكة تقطع وتعيد الـ request، لازم يعيد تسجيل نفسه بأمان من غير ما يتكرر في الداتابيز.
2. **س: إيه اللي يحصل لو `Node Registry` عنده 2 replicas والاتنين شغالين Failure Detector؟**
   - **ج:** على PostgreSQL بنستخدم `SELECT ... FOR UPDATE SKIP LOCKED`، فكل صف متقفل بـ replica واحدة بس والتانية بتعديه. وكمان خدمة Replication نفسها هتتعامل مع `node-down` بشكل idempotent.
3. **س: ليه بتسجّلوا `notification_pending` في الداتابيز بدل ما تبعتوا HTTP وخلاص؟**
   - **ج:** لو Replication وقع لحظيًا وقت ما node وقعت، الـ event مش هتضيع — هتتخزّن وتتعاد محاولتها تلقائيًا لحد ما تنجح (at-least-once delivery).

---

## T4 — عقدة التخزين (Storage Node)

### إيه اللي اتبنى؟
- قاعدة بيانات SQLite محلية لكل node جوه الـ volume بتاعها:
  - `objects(chunk_id PK, path, size, hash)`
  - `chaos_rules(id PK, type UNIQUE, value, enabled)`
- Endpoints للبيانات:
  - `PUT /objects/{chunk_id}`: بيتأكد من الـ `chunk_id` (منع path traversal)، يتحقق من `X-Chunk-SHA256` لو مبعوت، ويكتب الملف **atomically** (temp file + `fsync` + `os.replace`).
  - `GET /objects/{chunk_id}`: بيعيد حساب SHA-256 من الديسك ويقارنه بالمحفوظ في SQLite؛ لو الملف اتلعب فيه بيرجّع `500 CORRUPT_OBJECT`.
  - `DELETE /objects/{chunk_id}`: بيحذف الملف والصف من SQLite بشكل idempotent.
- Endpoints للـ Chaos Engineering:
  - `POST /chaos/latency`, `POST /chaos/error-rate`, `DELETE /chaos`.
  - الـ chaos بتتطبق **فقط** على `/objects/*`؛ الـ `/health` و `/ready` و `/metrics` مش بيتأثروا خالص.
- Background task بتسجّل الـ node في `Node Registry` عند التشغيل وتبعت heartbeat كل 5 ثواني بحجم البيانات الفعلي (`used_bytes`).

### أسئلة مناقشة متوقعة وإجاباتها
1. **س: ليه استخدمتوا temp file + `os.replace` بدل ما تكتبوا فوق الملف مباشرة؟**
   - **ج:** عشان نمنع partial writes — لو الـ pod وقع في نص الكتابة، الملف القديم مش هيبوظ ومش هيبقى فيه chunk ناقصة.
2. **س: ليه الـ chaos مينفعش تأثر على `/health` أو `/ready` أو `/metrics`؟**
   - **ج:** عشان إحنا بنختبر تعامل باقي النظام مع بطء أو أخطاء التخزين (latency/503) ومنبقاش بنفشل Prometheus scraping أو نخلي Kubernetes يقتل الـ pod قبل ما نشوف الجرافات بتتحرك.
3. **س: لو حد عدّل byte واحد في ملف الـ chunk على الديسك إيه اللي يحصل؟**
   - **ج:** `GET /objects/{chunk_id}` هيكتشف mismatch في SHA-256 ويرجّع `500 CORRUPT_OBJECT`، وبالتالي `Metadata` هيعمل fallback لنسخة تانية سليمة.

---

## T5 — خدمة النسخ المتماثل: التخطيط (Replication Planning)

### إيه اللي اتبنى؟
- جدولين مطابقين للـ spec:
  - `replication_policies(id PK, default_factor)` (متزرع بـ `default_factor = 2`).
  - `replication_tasks(id PK, chunk_id, source_node, target_node, status, attempts, last_error, created_at, updated_at)`.
- `POST /replication/plan`:
  - محمي بـ `X-Service-Token`.
  - بيجيب العقد الـ `UP` من `Node Registry`.
  - يستبعد `exclude_nodes` ويمنع التكرار.
  - يرتّب العقد حسب أقل `used_bytes` (balance by load) مع tie-break ثابت بالاسم، ويختار `factor` عقد مميزة.
  - لو أقل من عدد النسخ المطلوب (مثلاً عقدة واحدة بس `UP`)، يرجّع `503 INSUFFICIENT_STORAGE_NODES`.
- `GET /replication/tasks` جاهز للعرض مع فلاتر الحالة و Prometheus gauge `replication_tasks_total`.

### أسئلة مناقشة متوقعة وإجاباتها
1. **س: ليه الترتيب بـ `used_bytes` مهم؟**
   - **ج:** عشان نوزع الـ chunks بالتساوي على الـ 3 Storage Nodes ومفيش node تتملي قبل الباقيين (load balancing).
2. **س: إيه اللي يحصل لو فيه عقدة واحدة بس شغالة ورفعنا ملف؟**
   - **ج:** `POST /replication/plan` بيرفض يرجّع خطة ناقصة وبيرجّع `503` عشان منكتبش نسخة واحدة بس ونضحك على العميل إن الملف محفوظ بـ replication factor 2.

---

## T6 — خدمة البيانات الوصفية وتنسيق الملفات (Metadata Service)

### إيه اللي اتبنى؟
- قاعدة بيانات خاصة بالـ Metadata فيها 3 جداول مطابقة للـ spec:
  - `files(id, owner_id, filename, size, status, created_at)`
  - `chunks(id, file_id FK, chunk_no, hash, size, UNIQUE(file_id, chunk_no))`
  - `chunk_locations(id, chunk_id FK, node_id, UNIQUE(chunk_id, node_id))`
- الـ Endpoints للمستخدم (بتتحقق من الـ JWT عن طريق `Auth GET /auth/verify`):
  - `POST /files`: يقطّع الملف لـ chunks بحجم 1 MB، يحسب SHA-256 لكل chunk، يطلب خطة توزيع من `Replication /replication/plan`، يرفع لكل node، ومبيخلّيش حالة الملف `AVAILABLE` غير لما **كل** chunk يكون عندها نسختين فعليتين (وإلا يعمل `FAILED` وينظّف النسخ الجزئية).
  - `GET /files` و `GET /files/{id}`: بيعرضوا ملفات المستخدم صاحب التوكن فقط (owner isolation).
  - `GET /files/{id}/download`: بيجيب كل chunk بالترتيب من الـ Storage Nodes الـ `UP`؛ لو نسخة فشلت أو طلعت تالفة (hash mismatch)، بيعمل fallback تلقائي للنسخة التانية.
  - `DELETE /files/{id}`: يحذف بيانات الملف من DB وينظّف الـ chunks من الـ Storage Nodes.
- الـ Endpoints الداخلية (محمية بـ `X-Service-Token`):
  - `GET /chunks/{id}/replicas`, `PUT /chunks/{id}/replicas`
  - `GET /internal/nodes/{node_id}/chunks`, `GET /internal/chunks`

### أسئلة مناقشة متوقعة وإجاباتها
1. **س: ليه الملف بياخد حالة `UPLOADING` وبعدين `AVAILABLE`؟**
   - **ج:** عشان لو الرفع فشل في نص العملية، المستخدم ميلاقيش ملف ناقص ويفتكره سليم ومكتمل.
2. **س: ليه لو مستخدم تاني حاول يقرأ ملف مش بتاعه رجعتوا `404` مش `403`؟**
   - **ج:** عشان منكشفش إن الـ `file_id` ده موجود أصلاً لمستخدم تاني (anti-enumeration).
3. **س: إيه اللي يحصل لو نسخة من chunk باظت وقت التحميل؟**
   - **ج:** `Metadata` بيتحقق من SHA-256 لكل chunk وقت الـ download؛ لو فشل أو الـ node وقعت، بينقل تلقائيًا للنسخة التانية في `chunk_locations`.

---

## T7 — خدمة النسخ المتماثل: التعافي وفحص السلامة (Replication Recovery & Integrity)

### إيه اللي اتبنى؟
- أضفنا `replace_node` و `expected_hash` في جدول `replication_tasks`.
- `POST /replication/node-down`:
  - يستعلم من `Metadata` عن كل الـ chunks المتأثرة على الـ node اللي وقعت (`GET /internal/nodes/{id}/chunks`).
  - لكل chunk، يلاقي نسخة ناجية على node تانية `UP`، ويختار node هدف جديدة بأقل حمل (مع virtual load tracking داخل الدفعة عشان التوزيع يفضل متوازن).
  - بيضيف task في `replication_tasks` بشكل **idempotent** (لو فيه task شغالة أو `PENDING` لنفس `(chunk_id, target_node)` مبيكررهاش).
- **Persistent Background Worker** (`process_pending_tasks`):
  - بيستخدم `FOR UPDATE SKIP LOCKED` على Postgres عشان 2 replicas مينفذوش نفس الـ task مرتين.
  - ينسخ الـ chunk من الـ `source_node` للـ `target_node` مع التحقق من SHA-256.
  - بعد النجاح، يحدّث `Metadata` (`PUT /chunks/{id}/replicas`) عشان يضيف `target_node` ويشيل `replace_node`.
  - لو حصل خطأ، يعيد المحاولة لحد `TASK_MAX_ATTEMPTS` وبعدها يعلّمها `FAILED` مع `last_error`.
- `POST /integrity/check`:
  - يفحص كل الـ chunks للملفات الـ `AVAILABLE` على كل الـ replicas، يكتشف النسخ الناقصة أو التالفة (corrupt SHA-256)، ولو `auto_repair=true` ينشئ tasks إصلاح تلقائيًا.

### أسئلة مناقشة متوقعة وإجاباتها
1. **س: ليه التحديث في `Metadata` بيحصل بعد ما النسخ للـ `target_node` ينجح، مش قبله؟**
   - **ج:** عشان لو النسخ فشل في النص، الميتاداتا متبقاش بتشير لـ node مفيهاش الملف، والنظام يفضل عارف الحالة الحقيقية لحد ما إعادة المحاولة تنجح.
2. **س: إزاي بتضمنوا إن لو `Node Registry` بعت إشعار `node-down` مرتين، ميتعملش نسخ مضاعفة؟**
   - **ج:** `_enqueue_task_idempotent` بتتأكد إن مفيش task `PENDING` أو `IN_PROGRESS` لنفس `(chunk_id, target_node)` قبل ما تضيف صف جديد.
3. **س: إيه الفرق بين Failure Detection و Integrity Check؟**
   - **ج:** Failure Detection بيكتشف إن node كاملة وقفت (missed heartbeats). Integrity Check بيكتشف bit rot أو تلف صامت في ملفات chunk جوه node لسه `UP` وشغالة.

---

## T8 — Docker Compose والاختبار الشامل من البداية للنهاية (E2E)

### إيه اللي اتبنى؟
- `docker-compose.yml`: بيشغّل الـ 5 خدمات (`auth`, `metadata`, `node-registry`, `replication`, و 3 نسخ من `storage-node`) + `postgres:16-alpine` واحد + `prometheus` و `grafana`، وكل حاوية عليها `mem_limit` صغيرة عشان تناسب رام 8GB / WSL2 5GB.
- `infra/postgres/init-dbs.sh`: بيعمل **4 databases و 4 users منفصلين** (`auth_db`, `metadata_db`, `registry_db`, `replication_db`) ويسحب صلاحيات `PUBLIC` عشان مفيش خدمة تقدر تشوف بيانات خدمة تانية.
- `tests/e2e_test.py`: اختبار شامل يرفع ملف 3MB، يتأكد من توزيع الـ chunks، يحمل ويقارن SHA-256، يقتل Storage Node حقيقية، يستنى `Node Registry` و `Replication` يعيدوا النسخ لـ 2 نسخ سليمة، يعمل تحميل تاني + `integrity/check`، ويختبر الـ chaos isolation.
- ملحوظة أمينة: لأن Docker مش متثبّت على الجهاز ده، شغّلنا الاختبار الحقيقي بـ `--local` على 7 processes حقيقية (كل خدمات FastAPI شغالة فعليًا عبر HTTP).

### أسئلة مناقشة متوقعة وإجاباتها
1. **س: ليه حطيتوا 4 databases جوه PostgreSQL container واحدة بدل 4 containers؟**
   - **ج:** عشان قيود الرام (8GB / WSL2 5GB)، وفي نفس الوقت `init-dbs.sh` بيضمن عزل منطقي كامل (كل خدمة ليها DB و User مخصص و `REVOKE ALL FROM PUBLIC`).
2. **س: إيه اللي يثبت إن نظامك بيتعافى تلقائيًا لو Storage Node وقعت؟**
   - **ج:** اختبار `tests/e2e_test.py --local` بيقتل process فعلية لـ Storage Node، وبيثبت إن الـ Failure Detector كشفها `DOWN`، و `Replication` نسخ كل chunk متأثرة لعقدة تالتة وحدّث `Metadata`، والتحميل بعد العطل رجّع نفس الـ SHA-256 بالبايت.

---

## T9 — Kubernetes (Minikube Manifests)

### إيه اللي اتبنى؟
- Namespace: `k8s/namespace.yaml` (`cse474-dfs`).
- لكل خدمة (`auth`, `metadata`, `node-registry`, `replication`): `deployment.yaml` (`replicas: 2`, liveness `/health`, readiness `/ready`, limits صغيرة), `service.yaml` (ClusterIP), `configmap.yaml`, `secret.example.yaml` (placeholders فقط).
- `k8s/storage-node/`:
  - `statefulset.yaml` (`replicas: 3`, PVC لكل pod بـ `volumeClaimTemplates`, أسماء ثابتة `storage-0`, `storage-1`, `storage-2` عبر downward API).
  - `service-headless.yaml` (`clusterIP: None`) عشان كل node تاخد DNS ثابت (`storage-0.storage-headless...`).
  - `service.yaml` (ClusterIP).
- `k8s/postgres/` (StatefulSet + init-dbs.sh ConfigMap + secret.example.yaml) و `k8s/observability/monitoring.yaml` (Prometheus + Grafana).
- **ملاحظة مهمة للـ demo:** لما تمسح pod من StatefulSet (`kubectl delete pod storage-1`) Kubernetes بيرجعه بسرعة جدًا، فلو عايز تورّي الـ re-replication بوضوح، اعمل `kubectl scale statefulset storage --replicas=2` لمدة 20–30 ثانية.

### أسئلة مناقشة متوقعة وإجاباتها
1. **س: ليه `storage-node` عبارة عن StatefulSet مش Deployment؟**
   - **ج:** لأن كل عقدة تخزين ليها هوية ثابتة (`storage-0`, `storage-1`, `storage-2`) و volume/SQLite خاص بيها (`PVC`) لازم يفضل مربوط بنفس الاسم حتى لو الـ pod اتعمله restart.
2. **س: إيه فايدة الـ Headless Service (`clusterIP: None`)؟**
   - **ج:** بيدي كل pod في الـ StatefulSet عنوان DNS فردي ثابت بدل Load Balancer عشوائي، عشان `Metadata` و `Replication` يقدروا يكلّموا `storage-0` أو `storage-2` بالاسم مباشرة.

---

## T10 — المراقبة والرسوم البيانية (Observability: Prometheus + Grafana)

### إيه اللي اتبنى؟
- `observability/prometheus.yml`: يسحب `/metrics` كل 5 ثواني من كل الـ 5 خدمات.
- `observability/grafana/provisioning/`: datasource + dashboard متبرمجة جاهزة (`cse474-overview.json`) فيها:
  - Request Rate, Error Rate, Latency p95
  - Storage Nodes UP vs DOWN
  - Replication Tasks by Status
  - Storage Node Used Bytes
  - Injected Chaos (error rate / latency)

---

## T11 — خط التكامل والنشر المستمر (CI/CD: GitHub Actions)

### إيه اللي اتبنى؟
- `.github/workflows/ci-cd.yml` فيه الـ 8 مراحل المطلوبة في spec §7:
  1. Lint (`ruff` + `sync_common.py --check`)
  2. Unit Tests (matrix على الـ 5 خدمات)
  3. Integration E2E Test (`python tests/e2e_test.py --local`)
  4. Docker Build (matrix على الـ 5 خدمات)
  5. Push to GHCR
  6. Deploy to Minikube inside runner
  7. Smoke Test
  8. Tag Release (`v1.0.<run_number>`)
- **Rollback تلقائي:** step بـ `if: failure()` بيعمل `kubectl rollout undo` لكل الـ Deployments والـ StatefulSet، وفيه input `simulate_failure=true` في `workflow_dispatch` عشان تعرض للجنة تجربة Rollback حية من غير ما تكسر `main`.

---

## T12 & T13 — التوثيق والمخططات ودليل العرض (Deliverables & Demo Audit)

### إيه اللي اتبنى؟
- `README.md`: خطوات التشغيل محليًا، بـ Docker Compose، وعلى Minikube، مع روابط كل التوثيق.
- `docs/API.md`: توثيق كامل لكل endpoints في الـ 5 خدمات وشكل الـ JSON envelope والـ authentication.
- `docs/SERVICES.md`: ERD + Sequence Diagram بـ Mermaid لكل خدمة من الـ 5 خدمات.
- `docs/ARCHITECTURE.md`:
  - Event-Driven Architecture Diagram مع شرح صريح إن التواصل REST وإشعار `node-down` هو الـ event، ومرجعية لـ 3 أنظمة حقيقية (**HDFS/GFS**, **Amazon S3**, **Ceph**).
  - Collaboration Diagram (رفع ملف مع النسخ المتماثل).
  - Kubernetes Deployment Diagram.
- `docs/DEMO.md`: أوامر العرض النهائي لكل بند في Spec §9 + جدول Audit صريح (`done` / `partial` / `missing`).

### أسئلة مناقشة متوقعة وإجاباتها
1. **س: نظامك بيتواصل بـ REST فقط، فليه المخطط اسمه Event-Driven؟**
   - **ج:** لأننا بنميّز بين نمط الـ *architecture* وبروتوكول الـ *transport*. اكتشاف عطل عقدة (`node-down`) بيتعامل كـ event بيتسجّل في `registry_db` (`notification_pending=true`) ويتبعت كـ at-least-once HTTP notification لخدمة `Replication` اللي بتخزّنه كـ task دايمة وتعالجه بشكل غير متزامن (asynchronous worker).
2. **س: إيه أوجه الشبه بين نظامك و HDFS / Amazon S3؟**
   - **ج:** زي **HDFS/GFS**: فصل Metadata عن Data Nodes، تقسيم الملفات لـ chunks ثابتة، heartbeats لاكتشاف الأعطال، وإعادة نسخ تلقائية. وزي **Amazon S3**: checksums لكل object مع التحقق من السلامة وإعادة التدقيق في الخلفية (integrity check).
