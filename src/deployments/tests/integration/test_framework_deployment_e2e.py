"""Opt-in Docker integration matrix through DeploymentOrchestrator.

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
import urllib.request
import uuid
import zipfile
from dataclasses import replace

import docker
import pytest

from deployments.core.types import DeploymentConfig, NetworkSpec, VolumeSpec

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
        except (OSError, urllib.error.URLError) as exc:
            last_error = exc
            time.sleep(0.5)
    raise AssertionError(f"HTTP readiness timeout for {url}: {last_error}")


def _published_url(container, port):
    container.reload()
    bindings = container.attrs["NetworkSettings"]["Ports"][f"{port}/tcp"]
    assert bindings, f"container has no published binding for {port}/tcp"
    return f"http://127.0.0.1:{bindings[0]['HostPort']}"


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
    from deployments.core.manager.container_manager import Container
    from deployments.core.manager.network_manager import Network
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
        network = Network(network_name, "bridge", internal=False, attachable=True, labels=ownership).ensure()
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
        port = 80 if framework == "php" else 8000
        marker = case
        env.update({
            "APP_MARKER": marker,
            "E2E_FRAMEWORK": framework,
            "APP_KEY": "base64:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
        })
        if framework == "django":
            env["DJANGO_SETTINGS_MODULE"] = "config.settings"
        deployment = Deploy.objects.create(name=name[:50], service=service, version="1.00")
        dockerfile = (
            "FROM php:8.3-apache\nCOPY . /var/www/html\n"
            if framework in {"php", "laravel"}
            else "FROM python:3.11-slim\nWORKDIR /app\nCOPY . /app\nRUN pip install --no-cache-dir -r requirements.txt\n"
        )
        config = DeploymentConfig(
            name=name, tag="test", zip_path=source_zip,
            dockerfile_template=dockerfile,
            max_cpu=1, max_ram=768, networks=[NetworkSpec(network_name, "bridge", internal=False)],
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
            environment=env, runtime_options={"exposed_ports":{f"{port}/tcp":{}}, "port_bindings":{f"{port}/tcp":[{"HostIp":"127.0.0.1","HostPort":"0"}]}},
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
        app = client.containers.get(name)
        assert _labels(app).get("passdeployer.test_run") == case
        app.reload()
        assert app.status == "running", app.logs(tail=150).decode(errors="replace")
        assert (app.attrs.get("HostConfig") or {}).get("RestartPolicy", {}).get("Name") == "unless-stopped"
        ports = app.attrs["NetworkSettings"]["Ports"][f"{port}/tcp"]
        assert ports and ports[0]["HostIp"] in {"127.0.0.1", "0.0.0.0"}, ports
        base = _published_url(app, port)
        initial_health = _wait_http(base+"/health", timeout=60)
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
        with override_settings(DEPLOYMENT_REMOVE_STOPPED_CONTAINERS=False):
            StopService().execute(service.pk)
        service.refresh_from_db()
        assert service.status == "stopped" and service.desired_state == "stopped"
        assert app.reload() is None and app.status == "exited"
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
        app.reload()
        assert app.status == "running"
        base = _published_url(app, port)
        restarted_health = _wait_http(base+"/health")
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

        # Exercise the Docker engine restart policy with a tiny, deliberately
        # failing probe process. Killing Uvicorn itself is not deterministic:
        # its signal/shutdown path can race Docker's restart manager. The probe
        # uses the exact image built for this deployment, but overrides its
        # entrypoint so the assertion measures Docker policy, not ASGI behavior.
        if framework == "fastapi":
            restart_probe = client.containers.create(
                image=config.image_ref,
                name=f"{name}-restart-probe",
                entrypoint=["python"],
                command=[
                    "-c",
                    "import time; time.sleep(0.5); raise SystemExit(23)",
                ],
                restart_policy={"Name": "on-failure", "MaximumRetryCount": 2},
                labels={
                    **ownership,
                    "passdeployer.test_kind": "restart-policy-probe",
                },
            )
            restart_probe.start()
            deadline = time.monotonic() + 45
            while time.monotonic() < deadline:
                restart_probe.reload()
                state = dict(restart_probe.attrs.get("State") or {})
                restart_count = int(restart_probe.attrs.get("RestartCount", 0))
                if restart_probe.status == "exited" and restart_count >= 2:
                    break
                time.sleep(0.5)
            restart_probe.reload()
            probe_state = dict(restart_probe.attrs.get("State") or {})
            assert int(restart_probe.attrs.get("RestartCount", 0)) == 2, (
                "Docker did not apply the configured on-failure restart policy "
                f"twice: restart_count={restart_probe.attrs.get('RestartCount')} "
                f"state={probe_state} "
                f"policy={(restart_probe.attrs.get('HostConfig') or {}).get('RestartPolicy')} "
                f"logs={restart_probe.logs(tail=30).decode('utf-8', 'replace')}"
            )
            assert probe_state.get("ExitCode") == 23, probe_state
            # The actual app keeps the normal platform default.
            assert (
                (app.attrs.get("HostConfig") or {}).get("RestartPolicy") or {}
            ).get("Name") == "unless-stopped"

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
        app = client.containers.get(name)
        assert _labels(app).get("passdeployer.test_run") == case
        base = _published_url(app, port)
        health = _wait_http(base+"/health")
        assert health["status"] == "redeployed" and health["marker"] == marker + "-v2", health
        assert _http(base+"/db")["database"] == marker
        _assert_app_volume_file(app, app_volume_marker, marker)

        # A bad readiness path fails after the candidate starts, forcing the
        # orchestrator to restore the previous healthy runtime for every platform.
        failed_deploy = Deploy.objects.create(
            name=f"{name[:34]}-failed",
            service=service,
            version="1.02",
        )
        failed_config = replace(
            second_config,
            tag="test-failed",
            healthcheck_path="/__passdeployer_forced_failure__",
            health_timeout=12,
            labels={**ownership, "deployment.id":str(failed_deploy.pk), "service.id":str(service.pk)},
        )
        failed_result = DeploymentOrchestrator(
            deployment_id=str(failed_deploy.pk)
        ).deploy(failed_config)
        assert not failed_result.success, failed_result
        assert failed_result.rollback_performed and not failed_result.rollback_failed, failed_result
        app = client.containers.get(name)
        base = _published_url(app, port)
        restored_health = _wait_http(base+"/health")
        # Rollback restores the previous release/image, but the old container
        # may need its process restarted while it is renamed back into service.
        # The boot UUID is process identity, not release identity; assert the
        # stable application version marker and status instead.
        assert restored_health["status"] == health["status"], restored_health
        assert restored_health["marker"] == health["marker"], restored_health
        _assert_app_volume_file(app, app_volume_marker, marker)

        logs = app.logs(tail=250).decode("utf-8", "replace")
        assert "Traceback (most recent call last)" not in logs, logs
        assert "Fatal error" not in logs, logs
        app_image = client.images.get(second_config.image_ref)
        assert app_image.attrs["Config"]["Labels"].get("passdeployer.test_run") == case
        # Delete the stopped service through its lifecycle cleanup path, then
        # confirm that the app container is gone in Docker.
        service.refresh_from_db()
        if service.status != "stopped":
            with override_settings(DEPLOYMENT_REMOVE_STOPPED_CONTAINERS=False):
                StopService().execute(service.pk)
        from services.signals import delete_service_with_runtime_cleanup
        delete_service_with_runtime_cleanup(service.pk)
        assert not Service.objects.filter(pk=service.pk).exists()
        assert not Container(name).exists()
    finally:
        failures = []
        # Discover partial-failure app containers by exact ownership label.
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
                network.reload()
                if network.attrs.get("Labels",{}).get("passdeployer.test_run") == case and not network.attrs.get("Containers"):
                    network.remove()
                elif network.attrs.get("Labels",{}).get("passdeployer.test_run") != case:
                    failures.append("network ownership mismatch; preserved")
                else:
                    failures.append("owned network still attached; preserved")
            except docker.errors.NotFound:
                pass
            except Exception as exc:
                failures.append(f"owned network: {exc}")
        if source_zip and os.path.exists(source_zip):
            os.unlink(source_zip)
        client.close()
        if failures:
            raise AssertionError("ownership-scoped cleanup incomplete: " + "; ".join(failures))
