"""Opt-in Docker Swarm integration matrix through the Swarm-only deployment executor.

Run with PASSDEPLOYER_FRAMEWORK_E2E=1 and a disposable local Docker daemon.
The app, database, network, database volume, and registry-backed application
volume are labeled with a unique run identifier; cleanup verifies exact ownership.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from dataclasses import replace

import docker
import pytest

from deployments.core.types import DeploymentConfig, EndpointSpec, NetworkSpec, VolumeSpec

pytestmark = [
    pytest.mark.deployment_integration,
    pytest.mark.skipif(os.environ.get("PASSDEPLOYER_FRAMEWORK_E2E") != "1", reason="opt-in real Docker matrix"),
]

RUN_ID = os.environ.get("PASSDEPLOYER_TEST_RUN_ID", "") or f"local-{uuid.uuid4().hex}"
if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{7,100}", RUN_ID):
    raise RuntimeError("PASSDEPLOYER_TEST_RUN_ID must be a unique URL-safe identifier")

PY_DB = '''
import os, psycopg
def result():
  with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=5) as c:
    with c.cursor() as q:
      q.execute("CREATE TABLE IF NOT EXISTS e2e_marker(id int primary key,value text not null)")
      q.execute("CREATE TABLE IF NOT EXISTS e2e_crud(id int primary key,value text not null)")
      q.execute("INSERT INTO e2e_marker VALUES(1,%s) ON CONFLICT(id) DO NOTHING",(os.environ["APP_MARKER"],))
      q.execute("INSERT INTO e2e_crud VALUES(1,'created') ON CONFLICT(id) DO UPDATE SET value='created'")
      q.execute("SELECT value FROM e2e_crud WHERE id=1"); assert q.fetchone()[0]=='created'
      q.execute("UPDATE e2e_crud SET value='updated' WHERE id=1")
      q.execute("SELECT value FROM e2e_crud WHERE id=1"); assert q.fetchone()[0]=='updated'
      q.execute("DELETE FROM e2e_crud WHERE id=1")
      q.execute("SELECT count(*) FROM e2e_crud WHERE id=1"); assert q.fetchone()[0]==0
      q.execute("SELECT value FROM e2e_marker WHERE id=1"); return q.fetchone()[0]
'''


def _sources(framework: str, mode: str) -> dict[str, str]:
    if framework == "laravel":
        return {
            "composer.json": '''{"name":"passdeployer/framework-e2e","type":"project","require":{"php":"^8.3","ext-pdo_mysql":"*","ext-mysqli":"*","laravel/framework":"^13.0"},"autoload":{"psr-4":{"App\\\\":"app/"}},"config":{"optimize-autoloader":true,"sort-packages":true}}''',
            "artisan": "#!/usr/bin/env php\n<?php\ndefine('LARAVEL_START', microtime(true));\nrequire __DIR__.'/vendor/autoload.php';\n$app=require_once __DIR__.'/bootstrap/app.php';\n$status=$app->handleCommand(new Symfony\\Component\\Console\\Input\\ArgvInput);\nexit($status);\n",
            "bootstrap/app.php": "<?php\nuse Illuminate\\Foundation\\Application;\nreturn Application::configure(basePath: dirname(__DIR__))->withRouting(web: __DIR__.'/../routes/web.php', health: '/up')->create();\n",
            "bootstrap/providers.php": "<?php\nreturn [];\n",
            "public/index.php": "<?php\nuse Illuminate\\Http\\Request;\ndefine('LARAVEL_START', microtime(true));\nrequire __DIR__.'/../vendor/autoload.php';\n$app=require_once __DIR__.'/../bootstrap/app.php';\n$app->handleRequest(Request::capture());\n",
            "public/.htaccess": """<IfModule mod_rewrite.c>
    <IfModule mod_negotiation.c>
        Options -MultiViews -Indexes
    </IfModule>
    RewriteEngine On
    RewriteCond %{REQUEST_FILENAME} !-d
    RewriteCond %{REQUEST_FILENAME} !-f
    RewriteRule ^ index.php [L]
</IfModule>
""",
            "routes/web.php": '''<?php
use Illuminate\\Support\\Facades\\DB;
use Illuminate\\Support\\Facades\\Route;
Route::get('/health', fn () => response()->json(['status'=>'ok','marker'=>env('APP_MARKER')]));
Route::get('/db', function () {
    DB::statement('CREATE TABLE IF NOT EXISTS e2e_marker (id INT PRIMARY KEY, value VARCHAR(255) NOT NULL)');
    DB::statement('CREATE TABLE IF NOT EXISTS e2e_crud (id INT PRIMARY KEY, value VARCHAR(255) NOT NULL)');
    DB::statement('INSERT INTO e2e_marker(id,value) VALUES(1,?) ON DUPLICATE KEY UPDATE value=value', [env('APP_MARKER')]);
    DB::statement("INSERT INTO e2e_crud(id,value) VALUES(1,'created') ON DUPLICATE KEY UPDATE value='created'");
    $created=DB::table('e2e_crud')->where('id',1)->value('value');
    DB::table('e2e_crud')->where('id',1)->update(['value'=>'updated']);
    $updated=DB::table('e2e_crud')->where('id',1)->value('value');
    DB::table('e2e_crud')->where('id',1)->delete();
    $persisted=DB::table('e2e_marker')->where('id',1)->value('value');
    return response()->json(['framework'=>'laravel','database'=>$persisted,'crud'=>['create','read','update','delete'],'read_before_update'=>$created,'updated'=>$updated]);
});
''',
            "config/app.php": "<?php\nreturn ['name'=>env('APP_NAME','E2E'),'env'=>env('APP_ENV','production'),'debug'=>false,'url'=>'http://localhost','timezone'=>'UTC','locale'=>'en','fallback_locale'=>'en','faker_locale'=>'en_US','key'=>env('APP_KEY'),'cipher'=>'AES-256-CBC','previous_keys'=>[],'maintenance'=>['driver'=>'file','store'=>'database']];\n",
            "config/database.php": "<?php\nreturn ['default'=>env('DB_CONNECTION','mysql'),'connections'=>['mysql'=>['driver'=>'mysql','host'=>env('DB_HOST','127.0.0.1'),'port'=>env('DB_PORT','3306'),'database'=>env('DB_DATABASE','framework_e2e'),'username'=>env('DB_USERNAME','framework_e2e'),'password'=>env('DB_PASSWORD',''),'unix_socket'=>'','charset'=>'utf8mb4','collation'=>'utf8mb4_unicode_ci','prefix'=>'','prefix_indexes'=>true,'strict'=>true,'engine'=>null,'options'=>extension_loaded('pdo_mysql') ? array_filter([PDO::MYSQL_ATTR_SSL_CA=>env('MYSQL_ATTR_SSL_CA')]) : []]],'migrations'=>['table'=>'migrations','update_date_on_publish'=>true],'redis'=>[]];\n",
            "config/cache.php": "<?php\nreturn ['default'=>'file','stores'=>['file'=>['driver'=>'file','path'=>storage_path('framework/cache/data'),'lock_path'=>storage_path('framework/cache/data')]],'prefix'=>'e2e_cache'];\n",
            "config/logging.php": "<?php\nuse Monolog\\Handler\\StreamHandler;\nreturn ['default'=>'stderr','deprecations'=>['channel'=>'null','trace'=>false],'channels'=>['stderr'=>['driver'=>'monolog','level'=>'debug','handler'=>StreamHandler::class,'with'=>['stream'=>'php://stderr']],'null'=>['driver'=>'monolog','handler'=>Monolog\\Handler\\NullHandler::class]]];\n",
            "config/session.php": "<?php\nreturn ['driver'=>'file','lifetime'=>120,'expire_on_close'=>false,'encrypt'=>false,'files'=>storage_path('framework/sessions'),'connection'=>null,'table'=>'sessions','store'=>null,'lottery'=>[2,100],'cookie'=>'e2e_session','path'=>'/','domain'=>null,'secure'=>null,'http_only'=>true,'same_site'=>'lax','partitioned'=>false];\n",
            "config/view.php": "<?php\nreturn ['paths'=>[resource_path('views')],'compiled'=>env('VIEW_COMPILED_PATH',storage_path('framework/views'))];\n",
            "config/filesystems.php": "<?php\nreturn ['default'=>'local','disks'=>['local'=>['driver'=>'local','root'=>storage_path('app/private'),'serve'=>true,'throw'=>false],'public'=>['driver'=>'local','root'=>storage_path('app/public'),'url'=>env('APP_URL').'/storage','visibility'=>'public','throw'=>false]],'links'=>[public_path('storage')=>storage_path('app/public')]];\n",
            "config/queue.php": "<?php\nreturn ['default'=>'sync','connections'=>['sync'=>['driver'=>'sync']],'failed'=>['driver'=>'null']];\n",
            "config/mail.php": "<?php\nreturn ['default'=>'array','mailers'=>['array'=>['transport'=>'array']],'from'=>['address'=>'e2e@example.invalid','name'=>'E2E']];\n",
            "config/services.php": "<?php\nreturn [];\n",
            "routes/console.php": "<?php\n",
        }
    if framework == "fastapi":
        return {"requirements.txt": "fastapi\npsycopg[binary]\n", "app.py": PY_DB + '''
from fastapi import FastAPI
import os, uuid
BOOT_ID=uuid.uuid4().hex
app=FastAPI()
@app.get('/health')
def health(): return {'status':'ok','marker':os.environ['APP_MARKER'],'boot':BOOT_ID}
@app.get('/db')
def db(): return {'framework':'fastapi','database':result(),'crud':['create','read','update','delete']}
'''}
    if framework == "flask":
        return {"requirements.txt": "Flask\ngunicorn\npsycopg[binary]\n", "app.py": PY_DB + '''
from flask import Flask, jsonify
import os
app=Flask(__name__)
@app.get('/health')
def health(): return jsonify(status='ok',marker=os.environ['APP_MARKER'])
@app.get('/db')
def db(): return jsonify(framework='flask',database=result(),crud=['create','read','update','delete'])
'''}
    if framework == "django":
        return {
            "requirements.txt": "Django\npsycopg[binary]\n",
            "manage.py": "import os\nfrom django.core.management import execute_from_command_line\nos.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings')\nexecute_from_command_line()\n",
            "config/__init__.py": "",
            "config/settings.py": (
                "SECRET_KEY='e2e'\nDEBUG=False\nALLOWED_HOSTS=['*']\n"
                "ROOT_URLCONF='config.urls'\nINSTALLED_APPS=[]\nMIDDLEWARE=[]\n"
                + (
                    "ASGI_APPLICATION='config.asgi.application'\n"
                    if mode == "asgi"
                    else "WSGI_APPLICATION='config.wsgi.application'\n"
                )
            ),
            "config/urls.py": "from django.urls import path\nfrom .views import health,db\nurlpatterns=[path('health',health),path('db',db)]\n",
            "config/views.py": PY_DB + '''
import os
from django.http import JsonResponse
def health(request): return JsonResponse({'status':'ok','marker':os.environ['APP_MARKER']})
def db(request): return JsonResponse({'framework':'django','database':result(),'crud':['create','read','update','delete']})
''',
            "config/wsgi.py": "import os\nfrom django.core.wsgi import get_wsgi_application\nos.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings')\napplication=get_wsgi_application()\n",
            "config/asgi.py": "import os\nfrom django.core.asgi import get_asgi_application\nos.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings')\napplication=get_asgi_application()\n",
        }
    php_database = r'''<?php
header('Content-Type: application/json');
$d=new mysqli(getenv('DB_HOST'),getenv('DB_USER'),getenv('DB_PASSWORD'),getenv('DB_DATABASE'),(int)getenv('DB_PORT'));
if($d->connect_errno){http_response_code(503);echo json_encode(['error'=>$d->connect_error]);exit;}
$d->query('CREATE TABLE IF NOT EXISTS e2e_marker(id INT PRIMARY KEY,value VARCHAR(255) NOT NULL)');
$v=$d->real_escape_string(getenv('APP_MARKER'));
$d->query("INSERT INTO e2e_marker VALUES(1,'$v') ON DUPLICATE KEY UPDATE value=value");
$d->query('CREATE TABLE IF NOT EXISTS e2e_crud(id INT PRIMARY KEY,value VARCHAR(255) NOT NULL)');
$d->query("INSERT INTO e2e_crud VALUES(1,'created') ON DUPLICATE KEY UPDATE value='created'");
$r=$d->query('SELECT value FROM e2e_crud WHERE id=1')->fetch_assoc()['value'];
$d->query("UPDATE e2e_crud SET value='updated' WHERE id=1");
$u=$d->query('SELECT value FROM e2e_crud WHERE id=1')->fetch_assoc()['value'];$d->query('DELETE FROM e2e_crud WHERE id=1');
$p=$d->query('SELECT value FROM e2e_marker WHERE id=1')->fetch_assoc()['value'];
echo json_encode(['framework'=>'php','marker'=>getenv('APP_MARKER'),'database'=>$p,'crud'=>['create','read','update','delete'],'read_before_update'=>$r,'updated'=>$u]);
'''
    return {
        "composer.json": '''{"name":"passdeployer/php-e2e","require":{"php":"^8.3","ext-mysqli":"*"}}''',
        "index.php": php_database,
        "db/index.php": php_database,
        "health/index.php": '''<?php header('Content-Type: application/json'); echo json_encode(['status'=>'ok','marker'=>getenv('APP_MARKER')]);''',
    }


SCENARIOS = [
    pytest.param("laravel", "", "mariadb", id="laravel-apache-mariadb"),
    pytest.param("fastapi", "", "postgres", id="fastapi-uvicorn-postgres"),
    pytest.param("flask", "", "postgres", id="flask-gunicorn-postgres"),
    pytest.param("django", "wsgi", "postgres", id="django-wsgi-postgres"),
    pytest.param("django", "asgi", "postgres", id="django-asgi-postgres"),
    pytest.param("php", "", "mariadb", id="php-apache-mariadb"),
]


@pytest.fixture(scope="module", autouse=True)
def remove_owned_base_images_after_matrix():
    """Remove only base images built by this explicitly identified test run."""
    yield
    if (
        os.environ.get("PASSDEPLOYER_FRAMEWORK_E2E") != "1"
        or os.environ.get("PASSDEPLOYER_E2E_PRESERVE_BASE_IMAGES") == "1"
    ):
        return
    client = docker.from_env(timeout=20)
    failures = []
    try:
        for image in client.images.list(filters={"label": f"passdeployer.test_run={RUN_ID}"}):
            labels = (image.attrs.get("Config") or {}).get("Labels") or {}
            if labels.get("passdeployer.test_run") != RUN_ID:
                continue
            try:
                client.images.remove(image.id, force=False)
            except Exception as exc:
                failures.append(f"{image.id}: {exc}")
    finally:
        client.close()
    if failures:
        raise AssertionError("run-owned base-image cleanup incomplete: " + "; ".join(failures))


def _labels(resource):
    resource.reload()
    return dict(getattr(resource, "labels", None) or resource.attrs.get("Config", {}).get("Labels") or {})


def _unused_tcp_port():
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http(url):
    with urllib.request.urlopen(url, timeout=10) as response:
        assert response.status == 200
        return json.loads(response.read())


def _wait_http(url, *, timeout=45):
    deadline = time.monotonic() + timeout
    last_error = None
    while time.monotonic() < deadline:
        try:
            return _http(url)
        except urllib.error.HTTPError as exc:
            try:
                raw_body = exc.read()
                response_body = (
                    raw_body.decode("utf-8", "replace")
                    if isinstance(raw_body, bytes)
                    else str(raw_body or "")
                )
            except Exception as read_exc:
                response_body = f"<could not read response body: {read_exc}>"
            last_error = (
                f"{type(exc).__name__}: {exc}; "
                f"response_body={response_body[-4000:]}"
            )
            time.sleep(0.5)
        except (OSError, urllib.error.URLError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            time.sleep(0.5)
    raise AssertionError(f"HTTP readiness timeout for {url}: {last_error}")


def _wait_http_with_swarm_diagnostics(runtime, client, service_name, url, *, timeout=60):
    try:
        return _wait_http(url, timeout=timeout)
    except AssertionError as exc:
        state = runtime.inspect_service(service_name)
        pytest.fail(
            f"{exc}; swarm_state={state!r}; "
            f"task_containers={_swarm_task_container_diagnostics(client, state)!r}"
        )


def _published_url(client, service_name, target_port):
    service = client.services.get(service_name)
    service.reload()
    published = [
        int(item.get("PublishedPort") or 0)
        for item in ((service.attrs.get("Endpoint") or {}).get("Ports") or [])
        if int(item.get("TargetPort") or 0) == int(target_port)
        and str(item.get("Protocol") or "tcp").lower() == "tcp"
    ]
    assert published and published[0] > 0, (
        f"Swarm service {service_name!r} has no published TCP port for {target_port}"
    )
    return f"http://127.0.0.1:{published[0]}"


def _remove_test_network_after_drain(
    client,
    network_name: str,
    *,
    test_run_id: str,
    timeout: float = 20.0,
) -> None:
    """Remove only this run's network after Swarm has detached its endpoints.

    Swarm service removal and overlay-network endpoint cleanup are asynchronous.
    Poll the network's live inspection state for a bounded interval; never
    force-disconnect an endpoint or remove a network while attachments remain.
    """
    try:
        network = client.networks.get(str(network_name))
    except docker.errors.NotFound:
        return

    network.reload()
    deadline = time.monotonic() + max(float(timeout), 0.0)
    while True:
        attrs = network.attrs or {}
        labels = dict(attrs.get("Labels") or {})
        if (
            labels.get("managed-by") != "django-paas-deployer"
            or labels.get("passdeployer.test_run") != str(test_run_id)
        ):
            raise AssertionError(
                "test network ownership mismatch; resource preserved: "
                f"name={network_name!r}, labels={labels!r}"
            )

        attachments = dict(attrs.get("Containers") or {})
        if not attachments:
            network.remove()
            return

        if time.monotonic() >= deadline:
            # Include only Docker endpoint metadata needed to identify why
            # cleanup did not converge; do not disconnect or delete by name.
            remaining = {
                str(container_id): {
                    key: str(details.get(key) or "")
                    for key in ("Name", "EndpointID", "IPv4Address", "IPv6Address")
                }
                for container_id, details in attachments.items()
                if isinstance(details, dict)
            }
            raise AssertionError(
                "owned test network still has endpoints after the drain timeout; "
                f"resource preserved: name={network_name!r}, "
                f"timeout_seconds={float(timeout)}, endpoints={remaining!r}"
            )

        time.sleep(0.25)
        network.reload()


def _swarm_task_container_diagnostics(client, state, *, log_tail: int = 80) -> list[dict]:
    """Capture exact Swarm task/container evidence when no healthy task is found."""
    diagnostics = []
    for task in getattr(state, "tasks", ()) or ():
        row = {
            "task_id": str(getattr(task, "task_id", "") or ""),
            "desired_state": str(getattr(task, "desired_state", "") or ""),
            "state": str(getattr(task, "state", "") or ""),
            "node_id": str(getattr(task, "node_id", "") or ""),
            "container_id": str(getattr(task, "container_id", "") or ""),
            "error": str(getattr(task, "error", "") or ""),
            "message": str(getattr(task, "message", "") or ""),
            "exit_code": getattr(task, "exit_code", None),
        }
        container_id = row["container_id"]
        if container_id:
            try:
                container = client.containers.get(container_id)
                container.reload()
                attrs = getattr(container, "attrs", {}) or {}
                config = attrs.get("Config") or {}
                labels = dict(config.get("Labels") or {})
                row["container_status"] = str(getattr(container, "status", "") or "")
                row["container_state"] = dict(attrs.get("State") or {})
                row["swarm_labels"] = {
                    key: labels.get(key)
                    for key in (
                        "com.docker.swarm.task.id",
                        "com.docker.swarm.service.id",
                        "com.docker.swarm.service.name",
                        "com.docker.swarm.node.id",
                    )
                    if labels.get(key) is not None
                }
                raw_logs = container.logs(
                    stdout=True,
                    stderr=True,
                    tail=max(1, int(log_tail)),
                )
                row["container_logs"] = (
                    raw_logs.decode("utf-8", "replace")
                    if isinstance(raw_logs, bytes)
                    else str(raw_logs or "")
                )[-12000:]
                # Application-level errors (notably Laravel's bootstrap and
                # exception logs) are written to files rather than Docker's
                # stdout/stderr. Read only known, fixed diagnostic paths.
                try:
                    probe = container.exec_run(
                        [
                            "/bin/sh",
                            "-lc",
                            "for f in /app/storage/logs/laravel.log "
                            "/var/log/apache2/error.log /var/log/php_errors.log; do "
                            "if [ -r \"$f\" ]; then echo \"--- $f ---\"; "
                            "tail -n 60 \"$f\"; fi; done",
                        ]
                    )
                    raw_probe = getattr(probe, "output", b"")
                    row["application_logs"] = (
                        raw_probe.decode("utf-8", "replace")
                        if isinstance(raw_probe, bytes)
                        else str(raw_probe or "")
                    )[-12000:]
                except Exception as probe_exc:
                    row["application_logs_error"] = (
                        f"{type(probe_exc).__name__}: {probe_exc}"
                    )
            except docker.errors.NotFound:
                row["container_lookup"] = "not-found-on-connected-daemon"
            except Exception as exc:
                row["container_diagnostic_error"] = f"{type(exc).__name__}: {exc}"
        diagnostics.append(row)
    return diagnostics


def _wait_local_swarm_task_container(runtime, client, service_name: str, *, timeout: float = 60.0):
    """Wait for Docker's local task-container projection after Swarm reports readiness.

    Swarm may report a desired replica ready before the manager's local container
    listing and ContainerStatus projection have converged. The bounded poll is
    used consistently after first deploy, restart, redeploy and rollback.
    """
    deadline = time.monotonic() + max(1.0, float(timeout))
    last_state = None
    last_status = None
    while time.monotonic() < deadline:
        app = runtime.primary_task_container(service_name)
        if app is not None:
            try:
                app.reload()
                last_status = str(getattr(app, "status", "") or "").strip().lower()
                if last_status == "running":
                    return app
            except docker.errors.NotFound:
                last_status = "task-container-disappeared-during-inspection"
        last_state = runtime.inspect_service(service_name)
        time.sleep(0.5)

    pytest.fail(
        f"Swarm service {service_name!r} did not expose a locally running task container "
        f"within {float(timeout):.1f}s; local_status={last_status!r}; "
        f"state={last_state!r}; "
        f"task_containers={_swarm_task_container_diagnostics(client, last_state)!r}"
    )


def _assert_app_volume_file(container, path, value, *, create=False):
    """Write/read a marker on the registry-backed application volume."""
    command = "mkdir -p /data && "
    if create:
        command += f"printf '%s' '{value}' > '{path}' && "
    command += f"test \"$(cat '{path}')\" = '{value}' && cat '{path}'"
    result = container.exec_run(["/bin/sh", "-c", command], user="0")
    output = result.output.decode("utf-8", "replace")
    assert result.exit_code == 0, output
    assert output == value, output


def _redeployed_sources(framework: str, mode: str) -> dict[str, str]:
    """Return a real framework source tree with a visibly changed health response."""
    sources = _sources(framework, mode)
    target, old, new = {
        "fastapi": ("app.py", "'status':'ok'", "'status':'redeployed'"),
        "flask": ("app.py", "jsonify(status='ok'", "jsonify(status='redeployed'"),
        "django": ("config/views.py", "{'status':'ok'", "{'status':'redeployed'"),
        "php": ("health/index.php", "['status'=>'ok'", "['status'=>'redeployed'"),
        "laravel": ("routes/web.php", "['status'=>'ok'", "['status'=>'redeployed'"),
    }[framework]
    if old not in sources[target]:
        raise AssertionError(
            f"Could not prepare a meaningful {framework} redeployment: "
            f"health response token {old!r} was not found in {target}."
        )
    sources[target] = sources[target].replace(old, new, 1)
    return sources


def _wait_database(container, engine, *, timeout=90):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        container.reload()
        if container.status == "running":
            check = container.exec_run(
                ["pg_isready", "-U", "framework_e2e"]
                if engine == "postgres"
                else ["healthcheck.sh", "--connect", "--innodb_initialized"]
            )
            if check.exit_code == 0:
                return
        time.sleep(1)
    raise AssertionError(
        f"{engine} did not become ready after lifecycle operation: "
        f"{container.logs(tail=100).decode(errors='replace')}"
    )


@pytest.mark.parametrize("framework,server_type,engine", SCENARIOS)
@pytest.mark.django_db(transaction=True, databases=["default", "deployment_logs"])
def test_framework_deploys_through_real_orchestrator(framework, server_type, engine):
    from deployments.core.orchestrator import DeploymentOrchestrator
    from deployments.core.swarm import SwarmRuntime
    from deploy.models import Deploy, DeployLog
    from plans.models import Plan
    from services.models import PrivateNetwork, Service, Volume as RegistryVolume
    from users.models import User

    client = docker.from_env(timeout=20)
    endpoint = str(client.api.base_url).lower()
    if endpoint.startswith(("tcp://", "ssh://", "https://")) or not endpoint.startswith(("unix://", "npipe://", "http+docker://local")):
        client.close()
        pytest.fail(f"test Docker daemon must be local; found {endpoint}")
    client.ping()
    runtime = SwarmRuntime(client)
    runtime.assert_active()
    case = f"{RUN_ID}-{uuid.uuid4().hex[:10]}-{framework}-{server_type or 'default'}-{engine}"
    ownership = {"passdeployer.test_run": case, "passdeployer.test_case": framework + ("-" + server_type if server_type else "")}
    slug = f"{framework}-{server_type or 'default'}-{engine}-{uuid.uuid4().hex[:8]}"
    db_name = f"db-e2e-{slug}"
    network_name = None
    name = None
    volume_name = f"vol-e2e-{slug}-db"
    network = volume = database = None
    registry_volume_record = None
    registry_volume_source = None
    source_zip = None
    app = None
    try:
        tenant_name = f"e2e_{slug}"[:32]
        tenant = User.objects.create_user(username=tenant_name, email=f"{tenant_name}@example.invalid")
        plan = Plan.objects.create(name="Bronze", platform=framework, max_cpu=1, max_ram=768, max_storage=1)
        private_network = PrivateNetwork.objects.create(name=f"e2e-{slug}"[:50], user=tenant)
        network_name = private_network.get_docker_network_name()
        service = Service.objects.create(
            name=f"e2e-{uuid.uuid4().hex[:12]}", user=tenant, plan=plan,
            network=private_network, desired_state="running",
        )
        name = service.get_docker_service_name()
        runtime.ensure_network(
            network_name,
            attachable=True,
            internal=False,
            labels=ownership,
        )
        network = client.networks.get(network_name)
        network.reload()
        network_labels = dict(network.attrs.get("Labels") or {})
        assert network_labels.get("managed-by") == "django-paas-deployer"
        assert network_labels.get("passdeployer.test_run") == case, network_labels
        # This is a real PaaS registry allocation, not an untracked Docker volume.
        registry_volume_record = RegistryVolume.objects.create(
            name=f"e2e-{uuid.uuid4().hex[:20]}",
            user=tenant,
            service=service,
            default_bind="/data",
            default_mode="rw",
            service_attachments={str(service.pk): {"bind": "/data", "mode": "rw"}},
            size_mb=64,
        )
        registry_volume_source = registry_volume_record.get_docker_volume_name()
        # Keep the database disk independent so its data survives DB-container restarts.
        volume = client.volumes.create(name=volume_name, labels={"managed-by":"django-paas-deployer", **ownership})
        if engine == "postgres":
            db_image, db_path = "postgres:16", "/var/lib/postgresql/data"
            db_env = {"POSTGRES_DB":"framework_e2e", "POSTGRES_USER":"framework_e2e", "POSTGRES_PASSWORD":"framework-e2e-password"}
            env = {"DATABASE_URL":f"postgresql://framework_e2e:framework-e2e-password@{db_name}:5432/framework_e2e"}
        else:
            db_image, db_path = "mariadb:11.8", "/var/lib/mysql"
            db_env = {"MARIADB_DATABASE":"framework_e2e", "MARIADB_USER":"framework_e2e", "MARIADB_PASSWORD":"framework-e2e-password", "MARIADB_ROOT_PASSWORD":"root-framework-e2e-password"}
            env = {"DB_HOST":db_name, "DB_PORT":"3306", "DB_USER":"framework_e2e", "DB_USERNAME":"framework_e2e", "DB_PASSWORD":"framework-e2e-password", "DB_DATABASE":"framework_e2e"}
        database = client.containers.run(db_image, name=db_name, detach=True, network=network_name,
                                        environment=db_env, volumes={volume_name:{"bind":db_path,"mode":"rw"}},
                                        labels={"managed-by":"django-paas-deployer", **ownership})
        _wait_database(database, engine, timeout=150)

        handle = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
        source_zip = handle.name
        handle.close()
        with zipfile.ZipFile(source_zip, "w", zipfile.ZIP_DEFLATED) as archive:
            for path, content in _sources(framework, server_type).items():
                archive.writestr(path, content)
        port = 80 if framework in {"php", "laravel"} else 8000
        marker = case
        env.update({
            "APP_MARKER": marker,
            "E2E_FRAMEWORK": framework,
            "APP_KEY": "base64:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
        })
        if framework == "django":
            env["DJANGO_SETTINGS_MODULE"] = "config.settings"
        if framework == "laravel":
            # Make the MariaDB contract explicit in the integration fixture.
            env["DB_CONNECTION"] = "mysql"
        deployment = Deploy.objects.create(name=name[:50], service=service, version="1.00")
        dockerfile = (
            "FROM php:8.3-apache\nCOPY . /var/www/html\n"
            if framework in {"php", "laravel"}
            else "FROM python:3.11-slim\nWORKDIR /app\nCOPY . /app\nRUN pip install --no-cache-dir -r requirements.txt\n"
        )
        host_port = _unused_tcp_port()
        config = DeploymentConfig(
            name=name, tag="test", zip_path=source_zip,
            dockerfile_template=dockerfile,
            max_cpu=1, max_ram=768, networks=[NetworkSpec(network_name, "overlay", internal=False, attachable=True)],
            volumes=[
                VolumeSpec(
                    source=registry_volume_source,
                    target="/data",
                    mode="rw",
                    mount_type="volume",
                    create=True,
                    size_mb=int(registry_volume_record.size_mb),
                )
            ],
            port=port, read_only=False, platform=framework, platform_type="app",
            runtime_version="8.3" if framework in {"php", "laravel"} else "3.11", server_type=server_type or None,
            environment=env,
            endpoints=[
                EndpointSpec(
                    name="http",
                    target_port=port,
                    published_port=host_port,
                    protocol="tcp",
                    exposure="public",
                )
            ],
            labels={**ownership, "deployment.id":str(deployment.pk), "service.id":str(service.pk)},
            healthcheck_path="/health",
        health_timeout=180, start_timeout=120,
        )
        result = DeploymentOrchestrator(deployment_id=config.labels["deployment.id"]).deploy(config)
        if not result.success:
            captured = list(
                DeployLog.objects.using("deployment_logs")
                .filter(deploy_id=deployment.pk, event_type="deployment.container_logs")
                .values_list("details", flat=True)
            )
            pytest.fail(f"{result}\nCaptured container logs: {json.dumps(captured, default=str)}")
        app = _wait_local_swarm_task_container(runtime, client, name)
        assert _labels(app).get("passdeployer.test_run") == case
        assert str(app.status or "").lower() == "running", (
            f"Task container never reached running state: "
            f"status={app.status!r}, logs={app.logs(tail=150).decode(errors='replace')}"
        )
        service_state = runtime.inspect_service(name)
        assert service_state is not None
        assert service_state.restart_condition == "on-failure"
        base = _published_url(client, name, port)
        initial_health = _wait_http_with_swarm_diagnostics(
            runtime, client, name, base + "/health", timeout=60
        )
        assert initial_health["status"] == "ok" and initial_health["marker"] == marker
        app_volume = client.volumes.get(registry_volume_source)
        app_volume.reload()
        app_volume_labels = dict(app_volume.attrs.get("Labels") or {})
        assert app_volume_labels.get("passdeployer.test_run") == case, app_volume_labels
        assert app_volume_labels.get("passdeployer.volume") == str(registry_volume_record.pk), app_volume_labels
        assert app_volume_labels.get("passdeployer.user") == str(tenant.pk), app_volume_labels
        mounts = app.attrs.get("Mounts") or []
        assert any(
            mount.get("Destination") == "/data" and mount.get("Name") == registry_volume_source
            for mount in mounts
        ), mounts
        app_volume_marker = f"/data/marker-{uuid.uuid4().hex}.txt"
        _assert_app_volume_file(app, app_volume_marker, marker, create=True)
        data = _http(base+"/db")
        assert data["database"] == marker and data["crud"] == ["create","read","update","delete"], data
        if framework in {"php", "laravel"}:
            assert data["read_before_update"] == "created" and data["updated"] == "updated"
        # Drive the service's real stop operation so its desired/observed
        # state projection records a user-requested stop.
        service.status = "running"
        service.desired_state = "running"
        service.selected_deploy = deployment
        service.save(update_fields=["status", "desired_state", "selected_deploy"])
        deployment.status = "succeeded"
        deployment.save(update_fields=["status"])
        from deployments.celery.services.stop_service import StopService
        from django.test import override_settings
        StopService().execute(service.pk)
        service.refresh_from_db()
        assert service.status == "stopped" and service.desired_state == "stopped"
        stopped_state = runtime.inspect_service(name)
        assert stopped_state is not None
        assert stopped_state.replicas_desired == 0 and stopped_state.replicas_running == 0
        # Queue and execute the real restart worker with a lifecycle generation fence.
        from core.global_settings.config import SERVICE_STATUS_CHOICES
        from deployments.core.state.manager import StateManager
        from services.lifecycle import bump_lifecycle
        restart_generation = bump_lifecycle(service.pk, desired_state="running")
        restart_task_id = str(uuid.uuid4())
        StateManager.transition_service(
            service.pk,
            SERVICE_STATUS_CHOICES.QUEUED,
            update_fields={"task_id": restart_task_id},
        )
        from deployments.celery.tasks import restart_service
        restart_result = restart_service.apply(
            args=[str(service.pk)],
            kwargs={"expected_lifecycle_generation": restart_generation},
            task_id=restart_task_id,
            throw=True,
        )
        assert restart_result.successful(), restart_result.result
        service.refresh_from_db()
        assert service.status == SERVICE_STATUS_CHOICES.RUNNING
        assert service.desired_state == "running" and service.task_id is None
        app = _wait_local_swarm_task_container(runtime, client, name)
        base = _published_url(client, name, port)
        restarted_health = _wait_http_with_swarm_diagnostics(
            runtime, client, name, base + "/health"
        )
        assert restarted_health["marker"] == marker
        if framework == "fastapi":
            assert restarted_health["boot"] != initial_health["boot"]
        _assert_app_volume_file(app, app_volume_marker, marker)
        assert _http(base+"/db")["database"] == marker

        # Restart the independently owned database container and verify both
        # readiness and persisted application data through the app's HTTP API.
        database.restart(timeout=20)
        _wait_database(database, engine)
        assert _wait_http(base+"/db")["database"] == marker

        # Restart behavior is expressed by Swarm's service-level restart policy,
        # not a Docker Engine standalone-container policy.
        service_state = runtime.inspect_service(name)
        assert service_state is not None
        assert service_state.restart_condition == "on-failure"
        assert service_state.restart_max_attempts == 5

        # Redeploy every framework/runtime through the real orchestrator.
        redeployed_sources = _redeployed_sources(framework, server_type)
        with zipfile.ZipFile(source_zip, "w", zipfile.ZIP_DEFLATED) as archive:
            for path, content in redeployed_sources.items():
                archive.writestr(path, content)
        second_deploy = Deploy.objects.create(
            name=f"{name[:39]}-v2",
            service=service,
            version="1.01",
        )
        second_config = replace(
            config,
            tag="test-v2",
            environment={**env, "APP_MARKER": marker + "-v2"},
            labels={**ownership, "deployment.id":str(second_deploy.pk), "service.id":str(service.pk)},
        )
        second_result = DeploymentOrchestrator(
            deployment_id=str(second_deploy.pk)
        ).deploy(second_config)
        assert second_result.success, second_result
        app = _wait_local_swarm_task_container(runtime, client, name)
        assert _labels(app).get("passdeployer.test_run") == case
        base = _published_url(client, name, port)
        health = _wait_http_with_swarm_diagnostics(
            runtime, client, name, base + "/health"
        )
        assert health["status"] == "redeployed" and health["marker"] == marker + "-v2", health
        assert _http(base+"/db")["database"] == marker
        _assert_app_volume_file(app, app_volume_marker, marker)

        # A failing Docker Engine healthcheck must fail the candidate after
        # task startup and force the orchestrator to restore the previous
        # healthy service spec for every framework.
        failed_deploy = Deploy.objects.create(
            name=f"{name[:34]}-failed",
            service=service,
            version="1.02",
        )
        failed_config = replace(
            second_config,
            tag="test-failed",
            health_timeout=12,
            runtime_options={
                **dict(second_config.runtime_options or {}),
                "healthcheck": {
                    "test": ["CMD-SHELL", "exit 1"],
                    "interval": 1,
                    "timeout": 1,
                    "retries": 1,
                    "start_period": 0,
                },
            },
            labels={**ownership, "deployment.id":str(failed_deploy.pk), "service.id":str(service.pk)},
        )
        failed_result = DeploymentOrchestrator(
            deployment_id=str(failed_deploy.pk)
        ).deploy(failed_config)
        assert not failed_result.success, failed_result
        assert failed_result.rollback_performed and not failed_result.rollback_failed, failed_result
        app = _wait_local_swarm_task_container(runtime, client, name)
        base = _published_url(client, name, port)
        restored_health = _wait_http_with_swarm_diagnostics(
            runtime, client, name, base + "/health"
        )
        # Swarm rollback restores the previously healthy service spec/image.
        # The boot UUID is process identity, not release identity.
        assert restored_health["status"] == health["status"], restored_health
        assert restored_health["marker"] == health["marker"], restored_health
        _assert_app_volume_file(app, app_volume_marker, marker)

        logs = app.logs(tail=250).decode("utf-8", "replace")
        assert "Traceback (most recent call last)" not in logs, logs
        assert "Fatal error" not in logs, logs
        app_image = client.images.get(second_config.image_ref)
        assert app_image.attrs["Config"]["Labels"].get("passdeployer.test_run") == case
        # Delete the service through its lifecycle cleanup path, then confirm
        # that the Swarm service group is gone.
        service.refresh_from_db()
        if service.status != "stopped":
            with override_settings(DEPLOYMENT_REMOVE_STOPPED_CONTAINERS=False):
                StopService().execute(service.pk)
        from services.signals import delete_service_with_runtime_cleanup
        delete_service_with_runtime_cleanup(service.pk)
        assert not Service.objects.filter(pk=service.pk).exists()
        assert runtime.inspect_service(name) is None
        assert runtime.service_names_for_service(str(service.pk)) == []
        assert not RegistryVolume.objects.filter(pk=registry_volume_record.pk).exists()
        with pytest.raises(docker.errors.NotFound):
            client.volumes.get(registry_volume_source)
    finally:
        failures = []
        # Remove any partially-created application service group first. The
        # remaining direct containers are external DB fixtures for this test.
        try:
            if service is not None:
                runtime.remove_service_group(str(service.pk))
        except Exception as exc:
            failures.append(f"owned Swarm service group: {exc}")
        try:
            for candidate in client.containers.list(all=True, filters={"label":f"passdeployer.test_run={case}"}):
                if _labels(candidate).get("passdeployer.test_run") == case:
                    candidate.remove(force=True)
        except Exception as exc:
            failures.append(f"owned containers: {exc}")
        try:
            for image in client.images.list(filters={"label":f"passdeployer.test_run={case}"}):
                if image.attrs.get("Config",{}).get("Labels",{}).get("passdeployer.test_run") == case:
                    client.images.remove(image.id, force=False)
        except Exception as exc:
            failures.append(f"owned app images: {exc}")
        if registry_volume_record is not None and registry_volume_source:
            try:
                from deployments.core.manager.volume_manager import Volume as DockerVolume
                DockerVolume(
                    name=registry_volume_source,
                    require_managed=True,
                    service_id=str(service.pk),
                    volume_id=str(registry_volume_record.pk),
                    user_id=str(tenant.pk),
                    test_run_id=case,
                ).remove()
            except Exception as exc:
                failures.append(f"owned PaaS application volume: {exc}")
        if volume is not None:
            try:
                volume.reload()
                if volume.attrs.get("Labels",{}).get("passdeployer.test_run") == case:
                    volume.remove(force=False)
            except docker.errors.NotFound:
                pass
            except Exception as exc:
                failures.append(f"owned db volume: {exc}")
        if network is not None:
            try:
                _remove_test_network_after_drain(
                    client,
                    network.name,
                    test_run_id=case,
                    timeout=20.0,
                )
            except docker.errors.NotFound:
                pass
            except Exception as exc:
                failures.append(f"owned network: {exc}")
        if source_zip and os.path.exists(source_zip):
            os.unlink(source_zip)
        client.close()
        if failures:
            raise AssertionError("ownership-scoped cleanup incomplete: " + "; ".join(failures))



@pytest.mark.django_db(transaction=True, databases=["default", "deployment_logs"])
@pytest.mark.deployment_integration
def test_fastapi_production_deploy_service_executes_native_swarm_lifecycle():
    """Exercise the production Celery -> DeployService -> lifecycle executor path."""
    from django.core.files import File
    from django.core.files.storage import default_storage
    from core.global_settings.config import NameChoices, PlanTypeChoices, SERVICE_STATUS_CHOICES
    from deploy.models import Deploy, DeploymentStatusChoices, DeploymentResource
    from deployments.celery.tasks import deploy as deploy_task, restart_service
    from deployments.celery.services.stop_service import StopService
    from deployments.core.state.manager import StateManager
    from deployments.core.swarm import SwarmRuntime
    from deployments.core.manager.volume_manager import Volume as DockerVolume
    from services.lifecycle import bump_lifecycle
    from services.models import PrivateNetwork, Service, Volume as RegistryVolume
    from services.signals import delete_service_with_runtime_cleanup
    from plans.models import Plan
    from users.models import User

    client = docker.from_env(timeout=30)
    endpoint = str(client.api.base_url).lower()
    if endpoint.startswith(("tcp://", "ssh://", "https://")) or not endpoint.startswith(
        ("unix://", "npipe://", "http+docker://local")
    ):
        client.close()
        pytest.fail(f"Production framework E2E requires a local Docker daemon; found {endpoint}")
    client.ping()
    runtime = SwarmRuntime(client)
    runtime.assert_active()

    run_id = f"{RUN_ID}-{uuid.uuid4().hex[:12]}-fastapi-production"
    slug = f"fastapi-prod-{uuid.uuid4().hex[:10]}"
    marker = f"production-{uuid.uuid4().hex}"
    tenant = plan = private_network = service = registry_volume = deployment = None
    network = None
    source_zip = ""
    deployment_zip_name = ""
    revision_zip_name = ""
    volume_source = ""
    cleanup_failures = []

    try:
        tenant = User.objects.create_user(
            username=f"e2e_{slug}"[:32],
            email=f"{slug}@example.invalid",
        )
        plan = Plan.objects.create(
            name=NameChoices.BRONZE,
            platform="fastapi",
            plan_type=PlanTypeChoices.APP,
            max_cpu=1,
            max_ram=768,
            max_storage=1,
        )
        private_network = PrivateNetwork.objects.create(
            name=slug[:50],
            user=tenant,
        )
        network_name = private_network.get_docker_network_name()
        ownership = {
            "passdeployer.test_run": run_id,
            "passdeployer.test_case": "fastapi-production-lifecycle",
        }
        runtime.ensure_network(
            network_name,
            attachable=True,
            internal=False,
            labels=ownership,
        )
        network = client.networks.get(network_name)
        network.reload()
        network_labels = dict(network.attrs.get("Labels") or {})
        assert network_labels.get("managed-by") == "django-paas-deployer"
        assert network_labels.get("passdeployer.test_run") == run_id

        service = Service.objects.create(
            name=slug[:30],
            user=tenant,
            plan=plan,
            network=private_network,
            desired_state="stopped",
            read_only=False,
        )
        registry_volume = RegistryVolume.objects.create(
            name=f"e2e-{uuid.uuid4().hex[:20]}",
            user=tenant,
            service=service,
            default_bind="/data",
            default_mode="rw",
            service_attachments={
                str(service.pk): {"bind": "/data", "mode": "rw"}
            },
            size_mb=64,
        )
        volume_source = registry_volume.get_docker_volume_name()

        source_zip = tempfile.NamedTemporaryFile(suffix=".zip", delete=False).name
        with zipfile.ZipFile(source_zip, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(
                "requirements.txt",
                "fastapi\nuvicorn[standard]\n",
            )
            archive.writestr(
                "app.py",
                """import os
from fastapi import FastAPI

app = FastAPI()

@app.get("/health")
def health():
    return {"status": "ok", "marker": os.environ.get("APP_MARKER", "")}
""",
            )

        container_name = service.get_docker_service_name()
        published_port = _unused_tcp_port()
        config = {
            "platform": "fastapi",
            "source_kind": "zip",
            "python_version": "3.11",
            "server_type": "uvicorn",
            "start_command": "uvicorn app:app --host 0.0.0.0 --port 8000",
            "port": 8000,
            "env": {"APP_MARKER": marker},
            "runtime_options": {"read_only": False},
            "read_only": False,
            "healthcheck_path": "/health",
            "healthcheck_expected_status": [200],
            "healthcheck_timeout": 5,
            "health_timeout": 180,
            "start_timeout": 180,
            "endpoints": [
                {
                    "name": "http",
                    "target": 8000,
                    "published": published_port,
                    "protocol": "tcp",
                    "exposure": "public",
                }
            ],
            "labels": ownership,
        }

        # Queue through the same fenced PaaS lifecycle boundary used by the API.
        generation = bump_lifecycle(service.pk, desired_state="running")
        service.refresh_from_db()
        StateManager.transition_service(
            service.pk,
            SERVICE_STATUS_CHOICES.QUEUED,
            update_fields={"task_id": None},
            expected_lifecycle_generation=generation,
            expected_desired_state="running",
        )
        service.refresh_from_db()
        deployment = Deploy.objects.create(
            name=f"{slug}-v1"[:50],
            service=service,
            version="1.00",
            config=config,
            previous_deploy=service.selected_deploy,
        )
        with open(source_zip, "rb") as package:
            deployment.zip_file.save(
                f"{slug}-v1.zip",
                File(package),
                save=True,
            )
        deployment_zip_name = deployment.zip_file.name

        task_id = str(uuid.uuid4())
        task_result = deploy_task.apply(
            args=[str(deployment.pk)],
            task_id=task_id,
            throw=True,
        )
        assert task_result.successful(), task_result.result

        deployment.refresh_from_db()
        service.refresh_from_db()
        assert deployment.status == DeploymentStatusChoices.SUCCEEDED, deployment.error_message
        assert deployment.revision_id, "Production DeployService did not create an immutable revision."
        assert deployment.artifact_id and deployment.image_digest
        assert deployment.release_reference_id, "Native lifecycle did not create a Release."
        assert deployment.runtime_spec and deployment.runtime_spec_sha256
        assert service.status == SERVICE_STATUS_CHOICES.RUNNING
        assert service.desired_state == "running"
        assert str(service.active_revision_id) == str(deployment.revision_id)
        assert DeploymentResource.objects.filter(deployment=deployment).exists()

        if deployment.revision and deployment.revision.artifact_file:
            revision_zip_name = deployment.revision.artifact_file.name

        state = runtime.inspect_service(container_name)
        assert state is not None, "Production DeployService succeeded without a Swarm service."
        assert state.replicas_desired == 1 and state.replicas_running == 1, state
        assert state.restart_condition == "on-failure", state
        app = _wait_local_swarm_task_container(runtime, client, container_name)
        labels = _labels(app)
        assert labels.get("passdeployer.service") == str(service.pk), labels
        assert labels.get("passdeployer.deployment") == str(deployment.pk), labels

        base = _published_url(client, container_name, 8000)
        health = _wait_http_with_swarm_diagnostics(
            runtime,
            client,
            container_name,
            base + "/health",
            timeout=60,
        )
        assert health == {"status": "ok", "marker": marker}, health

        managed_volume = client.volumes.get(volume_source)
        managed_volume.reload()
        volume_labels = dict(managed_volume.attrs.get("Labels") or {})
        assert volume_labels.get("managed-by") == "django-paas-deployer"
        assert volume_labels.get("passdeployer.volume") == str(registry_volume.pk)
        assert volume_labels.get("passdeployer.user") == str(tenant.pk)
        assert volume_labels.get("passdeployer.service") == str(service.pk)
        mounts = app.attrs.get("Mounts") or []
        assert any(
            mount.get("Destination") == "/data"
            and mount.get("Name") == volume_source
            for mount in mounts
        ), mounts
        marker_path = f"/data/{marker}.txt"
        _assert_app_volume_file(app, marker_path, marker, create=True)

        # Stop and restart the service through the production lifecycle workers.
        StopService().execute(service.pk)
        service.refresh_from_db()
        assert service.status == SERVICE_STATUS_CHOICES.STOPPED
        assert service.desired_state == "stopped"
        assert client.volumes.get(volume_source) is not None

        restart_generation = bump_lifecycle(service.pk, desired_state="running")
        service.refresh_from_db()
        restart_task_id = str(uuid.uuid4())
        StateManager.transition_service(
            service.pk,
            SERVICE_STATUS_CHOICES.QUEUED,
            update_fields={"task_id": restart_task_id},
            expected_lifecycle_generation=restart_generation,
            expected_desired_state="running",
        )
        from deployments.celery.tasks import restart_service
        restart_result = restart_service.apply(
            args=[str(service.pk)],
            kwargs={"expected_lifecycle_generation": restart_generation},
            task_id=restart_task_id,
            throw=True,
        )
        assert restart_result.successful(), restart_result.result
        service.refresh_from_db()
        assert service.status == SERVICE_STATUS_CHOICES.RUNNING
        app = _wait_local_swarm_task_container(runtime, client, container_name)
        base = _published_url(client, container_name, 8000)
        restarted_health = _wait_http_with_swarm_diagnostics(
            runtime, client, container_name, base + "/health"
        )
        assert restarted_health == {"status": "ok", "marker": marker}, restarted_health
        _assert_app_volume_file(app, marker_path, marker)

        # Delete through the PaaS cleanup path and prove both registry and Docker
        # storage are gone; do not infer cleanup from a successful HTTP response.
        StopService().execute(service.pk)
        service.refresh_from_db()
        assert service.status == SERVICE_STATUS_CHOICES.STOPPED
        delete_service_with_runtime_cleanup(service.pk)
        assert not Service.objects.filter(pk=service.pk).exists()
        assert runtime.inspect_service(container_name) is None
        assert runtime.service_names_for_service(str(service.pk)) == []
        assert not RegistryVolume.objects.filter(pk=registry_volume.pk).exists()
        with pytest.raises(docker.errors.NotFound):
            client.volumes.get(volume_source)

    finally:
        if service is not None:
            try:
                if Service.objects.filter(pk=service.pk).exists():
                    service.refresh_from_db()
                    if str(service.status).lower() not in {
                        str(SERVICE_STATUS_CHOICES.STOPPED).lower(),
                        str(SERVICE_STATUS_CHOICES.FAILED).lower(),
                    }:
                        StopService().execute(service.pk)
                    if Service.objects.filter(pk=service.pk).exists():
                        delete_service_with_runtime_cleanup(service.pk)
            except Exception as exc:
                cleanup_failures.append(f"service cleanup: {type(exc).__name__}: {exc}")

        if registry_volume is not None and volume_source:
            try:
                if RegistryVolume.objects.filter(pk=registry_volume.pk).exists():
                    DockerVolume(
                        name=volume_source,
                        require_managed=True,
                        service_id=str(service.pk),
                        volume_id=str(registry_volume.pk),
                        user_id=str(tenant.pk),
                    ).remove()
                    RegistryVolume.objects.filter(pk=registry_volume.pk).delete()
            except docker.errors.NotFound:
                pass
            except Exception as exc:
                cleanup_failures.append(f"volume cleanup: {type(exc).__name__}: {exc}")

        try:
            if service is not None:
                runtime.remove_service_group(str(service.pk))
        except Exception as exc:
            cleanup_failures.append(f"Swarm service group cleanup: {type(exc).__name__}: {exc}")

        try:
            if network is not None:
                _remove_test_network_after_drain(
                    client,
                    network.name,
                    test_run_id=run_id,
                    timeout=20.0,
                )
        except docker.errors.NotFound:
            pass
        except Exception as exc:
            cleanup_failures.append(f"network cleanup: {type(exc).__name__}: {exc}")

        if deployment_zip_name:
            try:
                default_storage.delete(deployment_zip_name)
            except Exception as exc:
                cleanup_failures.append(f"deployment archive cleanup: {exc}")
        if revision_zip_name:
            try:
                default_storage.delete(revision_zip_name)
            except Exception as exc:
                cleanup_failures.append(f"revision archive cleanup: {exc}")
        if source_zip and os.path.exists(source_zip):
            os.unlink(source_zip)
        client.close()
        if cleanup_failures:
            raise AssertionError("production PaaS cleanup incomplete: " + "; ".join(cleanup_failures))
