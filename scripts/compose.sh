#!/bin/sh
set -eu

# Always run Compose from the repository root so .env and relative bind mounts
# resolve the same way regardless of the caller's working directory.
SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
cd "$SCRIPT_DIR/.."

# Preserve literal dollar signs in known .env secret values before Compose
# interpolation. Skip read-only/lifecycle commands so shutdown and diagnostics
# never depend on a mutating environment-normalization helper.
COMPOSE_COMMAND=""
for arg in "$@"; do
    case "$arg" in
        up|start|restart|create|run|build|pull|down|stop|logs|ps)
            COMPOSE_COMMAND=$arg
            break
            ;;
    esac
done
case "$COMPOSE_COMMAND" in
    down|stop|logs|ps)
        ;;
    *)
        if [ -f .env ]; then
            if command -v python3 >/dev/null 2>&1; then
                python3 "$SCRIPT_DIR/normalize_compose_env.py" .env
            else
                echo "WARNING: python3 is unavailable; quote .env secret values containing literal dollar signs before running Compose." >&2
            fi
        fi
        ;;
esac

# Read one KEY=value from .env without sourcing it as shell code.
# Matrix PostgreSQL passwords should be generated as hex (e.g. openssl rand -hex 32).
dotenv_value() {
    key=$1
    [ -f .env ] || return 0
    awk -v wanted="$key" '
        /^[[:space:]]*#/ { next }
        index($0, "=") > 0 {
            name = substr($0, 1, index($0, "=") - 1)
            if (name == wanted) {
                value = substr($0, index($0, "=") + 1)
                sub(/\r$/, "", value)
                sub(/^[[:space:]]+/, "", value)
                single_quote = sprintf("%c", 39)
                double_quote = sprintf("%c", 34)
                first = substr(value, 1, 1)
                if (first == single_quote) {
                    parsed = ""
                    closed = 0
                    for (i = 2; i <= length(value); i++) {
                        ch = substr(value, i, 1)
                        if (ch == "\\" && substr(value, i + 1, 1) == single_quote) {
                            parsed = parsed single_quote
                            i++
                            continue
                        }
                        if (ch == single_quote) { closed = 1; break }
                        parsed = parsed ch
                    }
                    if (!closed) next
                    value = parsed
                } else if (first == double_quote) {
                    parsed = ""
                    escaped = 0
                    closed = 0
                    for (i = 2; i <= length(value); i++) {
                        ch = substr(value, i, 1)
                        if (escaped) {
                            if (ch == "n") parsed = parsed "\n"
                            else if (ch == "r") parsed = parsed "\r"
                            else if (ch == "t") parsed = parsed "\t"
                            else if (ch == double_quote) parsed = parsed double_quote
                            else if (ch == "\\") parsed = parsed "\\"
                            else parsed = parsed "\\" ch
                            escaped = 0
                            continue
                        }
                        if (ch == "\\") { escaped = 1; continue }
                        if (ch == double_quote) { closed = 1; break }
                        parsed = parsed ch
                    }
                    if (!closed) next
                    value = parsed
                } else {
                    sub(/[[:space:]]+#.*/, "", value)
                }
                found = 1
            }
        }
        END { if (found) print value }
    ' .env
}

setting() {
    key=$1
    value=$(printenv "$key" 2>/dev/null || true)
    if [ -n "$value" ]; then
        printf '%s' "$value"
    else
        dotenv_value "$key"
    fi
}


# Docker SDK reads registry auth from DOCKER_CONFIG/config.json while it builds
# images. The Compose file mounts this host directory read-only into build
# workers; it is deliberately not copied into application runtime containers.
DOCKER_HOST_CONFIG_DIR=$(setting DOCKER_HOST_CONFIG_DIR)
if [ -z "$DOCKER_HOST_CONFIG_DIR" ]; then
    DOCKER_HOST_CONFIG_DIR=${DOCKER_CONFIG:-${HOME:-/root}/.docker}
fi
export DOCKER_HOST_CONFIG_DIR
if [ ! -d "$DOCKER_HOST_CONFIG_DIR" ]; then
    echo "WARNING: Docker config directory '$DOCKER_HOST_CONFIG_DIR' does not exist; private base-image pulls will have no credentials." >&2
fi


# Return the Docker networks attached to a container, one name per line.
container_networks() {
    docker inspect --format '{{range $name, $config := .NetworkSettings.Networks}}{{println $name}}{{end}}' "$1" 2>/dev/null
}

has_network() {
    printf '%s\n' "$2" | grep -F -x -q -- "$1"
}

# MATRIX_POSTGRES_HOST is a DNS name used by Django; it is not necessarily the
# Docker container name. Prefer an explicit container setting, then a direct
# name match, then discover a running container that advertises the host as a
# hostname/network alias.
resolve_postgres_container() {
    if [ -n "$MATRIX_POSTGRES_CONTAINER" ]; then
        docker inspect "$MATRIX_POSTGRES_CONTAINER" >/dev/null 2>&1 || return 1
        printf '%s' "$MATRIX_POSTGRES_CONTAINER"
        return 0
    fi

    if docker inspect "$MATRIX_POSTGRES_HOST" >/dev/null 2>&1; then
        container_running=$(docker inspect --format '{{.State.Running}}' "$MATRIX_POSTGRES_HOST" 2>/dev/null || true)
        if [ "$container_running" = "true" ]; then
            printf '%s' "$MATRIX_POSTGRES_HOST"
            return 0
        fi
    fi

    for container_id in $(docker ps -q); do
        container_aliases=$(docker inspect --format '{{.Name}} {{.Config.Hostname}}{{range .NetworkSettings.Networks}}{{range .Aliases}} {{.}}{{end}}{{end}}' "$container_id" 2>/dev/null || true)
        case " $container_aliases " in
            *" $MATRIX_POSTGRES_HOST "*)
                printf '%s' "$container_id"
                return 0
                ;;
        esac
    done

    return 1
}

# During shared-Postgres starts, make sure Compose connects to the network that
# actually contains the existing PostgreSQL container. This avoids a Django
# restart loop when MATRIX_DOCKER_NETWORK was copied from a different install.
preflight_matrix_postgres_network() {
    compose_command=""
    for arg in "$@"; do
        case "$arg" in
            up|start|restart|run|create) compose_command=$arg; break ;;
        esac
    done
    [ -n "$compose_command" ] || return 0

    postgres_container=$(resolve_postgres_container) || {
        if [ -n "$MATRIX_POSTGRES_CONTAINER" ]; then
            echo "ERROR: Cannot inspect MATRIX_POSTGRES_CONTAINER='$MATRIX_POSTGRES_CONTAINER'." >&2
            echo "Check the exact container name with: docker ps --format '{{.Names}}'" >&2
        else
            echo "ERROR: No running Docker container named '$MATRIX_POSTGRES_HOST' or advertising it as a network alias was found." >&2
            echo "Run: docker ps --format 'table {{.Names}} {{.Status}} {{.Image}}'" >&2
            echo "If the database container has a different name and no '$MATRIX_POSTGRES_HOST' alias, set MATRIX_POSTGRES_CONTAINER in .env to its actual name." >&2
        fi
        return 2
    }

    postgres_networks=$(container_networks "$postgres_container") || {
        echo "ERROR: Cannot read Docker network membership for '$postgres_container'." >&2
        return 2
    }
    if [ -z "$(printf '%s' "$postgres_networks" | tr -d '[:space:]')" ]; then
        echo "ERROR: Docker container '$postgres_container' has no attached network. Make sure the Matrix PostgreSQL container is running." >&2
        return 2
    fi

    case "$MATRIX_DOCKER_NETWORK" in
        bridge|host|none)
            echo "ERROR: MATRIX_DOCKER_NETWORK='$MATRIX_DOCKER_NETWORK' is a special Docker network and does not provide the user-defined network DNS required for '$MATRIX_POSTGRES_HOST'." >&2
            return 2
            ;;
    esac

    if ! has_network "$MATRIX_DOCKER_NETWORK" "$postgres_networks"; then
        synapse_networks=$(container_networks synapse 2>/dev/null || true)
        candidates=""
        for candidate in $postgres_networks; do
            case "$candidate" in bridge|host|none) continue ;; esac
            if [ -n "$synapse_networks" ] && ! has_network "$candidate" "$synapse_networks"; then
                continue
            fi
            candidates="${candidates}${candidates:+
}$candidate"
        done

        candidate_count=$(printf '%s\n' "$candidates" | awk 'NF { count++ } END { print count + 0 }')
        if [ "$candidate_count" -ne 1 ]; then
            echo "ERROR: MATRIX_DOCKER_NETWORK='$MATRIX_DOCKER_NETWORK' does not contain '$MATRIX_POSTGRES_HOST', and the correct shared network is not unambiguous." >&2
            echo "Networks attached to '$MATRIX_POSTGRES_HOST':" >&2
            printf '%s\n' "$postgres_networks" >&2
            if [ -n "$synapse_networks" ]; then
                echo "Networks attached to 'synapse':" >&2
                printf '%s\n' "$synapse_networks" >&2
            fi
            echo "Set MATRIX_DOCKER_NETWORK in .env to the user-defined network shared by the Matrix PostgreSQL container and Synapse." >&2
            return 2
        fi

        MATRIX_DOCKER_NETWORK=$(printf '%s\n' "$candidates" | awk 'NF { print; exit }')
        echo "WARNING: MATRIX_DOCKER_NETWORK did not match '$MATRIX_POSTGRES_HOST'; using detected network '$MATRIX_DOCKER_NETWORK'." >&2
    fi

    if ! docker network inspect "$MATRIX_DOCKER_NETWORK" >/dev/null 2>&1; then
        echo "ERROR: Docker network '$MATRIX_DOCKER_NETWORK' is not present. Start the Matrix Compose project or set MATRIX_DOCKER_NETWORK to its existing network." >&2
        return 2
    fi

    export MATRIX_DOCKER_NETWORK
}

# Prepare the shared reverse-proxy network before Compose creates containers.
# Swarm workloads require an attachable overlay; the standalone Docker runtime
# uses a regular bridge. Keeping this network external preserves it across
# Compose down/up cycles because deployed workloads also depend on it.
prepare_proxy_network() {
    compose_command=
    for arg in "$@"; do
        case "$arg" in
            up|start|restart|create|run)
                compose_command=$arg
                break
                ;;
        esac
    done
    [ -n "$compose_command" ] || return 0

    SWARM_ENABLED=$(setting SWARM_ENABLED)
    : "${SWARM_ENABLED:=1}"
    swarm_state=$(docker info --format '{{.Swarm.LocalNodeState}}' 2>/dev/null || true)
    case "$(printf '%s' "$SWARM_ENABLED" | tr '[:upper:]' '[:lower:]')" in
        1|true|yes|on)
            if [ "$swarm_state" != active ]; then
                echo "ERROR: SWARM_ENABLED is enabled but this Docker node is not an active Swarm node (state=$swarm_state)." >&2
                echo "Restore Swarm manager availability or set SWARM_ENABLED=0 to use the standalone Docker runtime." >&2
                return 2
            fi
            swarm_manager=$(docker info --format '{{.Swarm.ControlAvailable}}' 2>/dev/null || true)
            if [ "$swarm_manager" != true ]; then
                echo "ERROR: SWARM_ENABLED is enabled but this Docker node is not a Swarm manager." >&2
                echo "Run ./scripts/compose.sh on an active Swarm manager." >&2
                return 2
            fi
            expected_driver=overlay
            expected_scope=swarm
            ;;
        0|false|no|off)
            expected_driver=bridge
            expected_scope=local
            ;;
        *)
            echo "ERROR: SWARM_ENABLED must be 0/1, true/false, yes/no, or on/off." >&2
            return 2
            ;;
    esac

    if ! docker network inspect proxy_net >/dev/null 2>&1; then
        if [ "$expected_driver" = overlay ]; then
            create_error=$(docker network create --driver overlay --attachable proxy_net 2>&1) || {
                if ! docker network inspect proxy_net >/dev/null 2>&1; then
                    echo "ERROR: Could not create the shared proxy_net overlay network." >&2
                    printf '%s\n' "$create_error" >&2
                    echo "Check Docker Swarm manager health and overlay/VXLAN connectivity before retrying." >&2
                    return 2
                fi
            }
        else
            create_error=$(docker network create --driver bridge proxy_net 2>&1) || {
                if ! docker network inspect proxy_net >/dev/null 2>&1; then
                    echo "ERROR: Could not create the shared proxy_net bridge network." >&2
                    printf '%s\n' "$create_error" >&2
                    return 2
                fi
            }
        fi
    fi

    actual_driver=$(docker network inspect --format '{{.Driver}}' proxy_net 2>/dev/null || true)
    actual_scope=$(docker network inspect --format '{{.Scope}}' proxy_net 2>/dev/null || true)
    is_internal=$(docker network inspect --format '{{.Internal}}' proxy_net 2>/dev/null || true)
    if [ "$actual_driver" != "$expected_driver" ] || [ "$actual_scope" != "$expected_scope" ] || [ "$is_internal" != false ]; then
        echo "ERROR: proxy_net is incompatible with the selected runtime (driver=$actual_driver scope=$actual_scope internal=$is_internal; expected driver=$expected_driver scope=$expected_scope internal=false)." >&2
        echo "The network is shared with deployed applications and will not be removed automatically. Inspect it with: docker network inspect proxy_net" >&2
        return 2
    fi

    if [ "$expected_driver" = overlay ]; then
        attachable=$(docker network inspect --format '{{.Attachable}}' proxy_net 2>/dev/null || true)
        [ "$attachable" = true ] || {
            echo "ERROR: proxy_net is an overlay network but is not attachable." >&2
            echo "Because deployed applications may use this network, recreate it only after safely moving/removing its attached workloads." >&2
            return 2
        }
    fi
}

# Prepare the external runtime-log network for Compose. Swarm uses an
# attachable overlay; standalone Docker uses an internal bridge. The web
# service always references this external network, even when collection is off.
prepare_runtime_log_ingestion() {
    compose_command=
    for arg in "$@"; do
        case "$arg" in
            up|start|restart|create|run|logs|ps|stop|down)
                compose_command=$arg
                break
                ;;
        esac
    done
    [ -n "$compose_command" ] || return 0

    [ -f .env ] || {
        echo "ERROR: .env is required. Copy .env.example to .env first." >&2
        return 2
    }

    LOG_INGEST_ENABLED=$(setting LOG_INGEST_ENABLED)
    : "${LOG_INGEST_ENABLED:=1}"
    SWARM_ENABLED=$(setting SWARM_ENABLED)
    : "${SWARM_ENABLED:=1}"
    swarm_state=$(docker info --format '{{.Swarm.LocalNodeState}}' 2>/dev/null || true)

    case "$(printf '%s' "$SWARM_ENABLED" | tr '[:upper:]' '[:lower:]'):$swarm_state" in
        1:active|true:active|yes:active|on)
            runtime_mode=swarm
            expected_driver=overlay
            profile=runtime-logs
            ;;
        *)
            runtime_mode=docker
            expected_driver=bridge
            profile=docker-logs
            ;;
    esac

    case "$(printf '%s' "$LOG_INGEST_ENABLED" | tr '[:upper:]' '[:lower:]')" in
        1|true|yes|on)
            case ",${COMPOSE_PROFILES:-}," in
                *,${profile},*) ;;
                ,,) COMPOSE_PROFILES=$profile ;;
                *) COMPOSE_PROFILES="${COMPOSE_PROFILES},${profile}" ;;
            esac
            export COMPOSE_PROFILES
            ;;
    esac

    # Read-only/lifecycle commands must not create networks, credentials, or
    # host socket directories as a side effect.
    case "$compose_command" in
        logs|ps|stop|down) return 0 ;;
    esac

    LOG_INGEST_NETWORK=$(setting LOG_INGEST_NETWORK)
    : "${LOG_INGEST_NETWORK:=deploy_log_ingest}"
    printf '%s' "$LOG_INGEST_NETWORK" | grep -Eq '^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$' || {
        echo "ERROR: Invalid LOG_INGEST_NETWORK name." >&2
        return 2
    }
    export LOG_INGEST_NETWORK

    # The network is required by the web service even when log collection is
    # disabled, so it is intentionally prepared before checking the feature flag.
    if ! docker network inspect "$LOG_INGEST_NETWORK" >/dev/null 2>&1; then
        if [ "$expected_driver" = "overlay" ]; then
            docker network create --driver overlay --attachable --internal "$LOG_INGEST_NETWORK" >/dev/null
        else
            docker network create --driver bridge --internal "$LOG_INGEST_NETWORK" >/dev/null
        fi
    fi

    actual_driver=$(docker network inspect --format '{{.Driver}}' "$LOG_INGEST_NETWORK" 2>/dev/null || true)
    is_internal=$(docker network inspect --format '{{.Internal}}' "$LOG_INGEST_NETWORK" 2>/dev/null || true)
    if [ "$actual_driver" != "$expected_driver" ] || [ "$is_internal" != "true" ]; then
        echo "ERROR: $LOG_INGEST_NETWORK must be an internal $expected_driver network (driver=$actual_driver internal=$is_internal)." >&2
        return 2
    fi
    if [ "$expected_driver" = "overlay" ]; then
        attachable=$(docker network inspect --format '{{.Attachable}}' "$LOG_INGEST_NETWORK" 2>/dev/null || true)
        [ "$attachable" = "true" ] || {
            echo "ERROR: $LOG_INGEST_NETWORK must be attachable." >&2
            return 2
        }
    fi

    # Standalone Docker keeps the legacy Engine API collector and does not
    # need the Fluentd Unix socket or an ingestion credential.
    [ "$runtime_mode" = "swarm" ] || return 0
    case "$(printf '%s' "$LOG_INGEST_ENABLED" | tr '[:upper:]' '[:lower:]')" in
        1|true|yes|on) ;;
        *) return 0 ;;
    esac

    LOG_FORWARD_SOCKET_PATH=$(setting LOG_FORWARD_SOCKET_PATH)
    : "${LOG_FORWARD_SOCKET_PATH:=/run/passdeployer-logs/forward.sock}"
    case "$LOG_FORWARD_SOCKET_PATH" in
        /run/*/*.sock) ;;
        *)
            echo "ERROR: LOG_FORWARD_SOCKET_PATH must be a .sock path under /run." >&2
            return 2
            ;;
    esac
    LOG_FORWARD_SOCKET_DIR=$(dirname "$LOG_FORWARD_SOCKET_PATH")
    export LOG_FORWARD_SOCKET_PATH LOG_FORWARD_SOCKET_DIR

    LOG_INGEST_SHARED_TOKEN=$(setting LOG_INGEST_SHARED_TOKEN)
    if [ -z "$LOG_INGEST_SHARED_TOKEN" ]; then
        command -v openssl >/dev/null 2>&1 || {
            echo "ERROR: openssl is required to generate LOG_INGEST_SHARED_TOKEN." >&2
            return 2
        }
        LOG_INGEST_SHARED_TOKEN=$(openssl rand -hex 32)
        [ -n "$LOG_INGEST_SHARED_TOKEN" ] || {
            echo "ERROR: Could not generate LOG_INGEST_SHARED_TOKEN." >&2
            return 2
        }

        # Use a temporary file beside .env so replacement remains atomic.
        token_file=$(mktemp .env.XXXXXX)
        if ! awk -v token="$LOG_INGEST_SHARED_TOKEN" '
            /^LOG_INGEST_SHARED_TOKEN=/ {
                if (!replaced) print "LOG_INGEST_SHARED_TOKEN=" token
                replaced = 1
                next
            }
            { print }
            END { if (!replaced) print "LOG_INGEST_SHARED_TOKEN=" token }
        ' .env > "$token_file"; then
            rm -f "$token_file"
            echo "ERROR: Could not update LOG_INGEST_SHARED_TOKEN in .env." >&2
            return 2
        fi
        chmod 600 "$token_file"
        mv "$token_file" .env
        chmod 600 .env
        echo "Generated LOG_INGEST_SHARED_TOKEN in .env."
    fi
    export LOG_INGEST_SHARED_TOKEN

    # This helper handles privilege elevation itself when invoked by a
    # non-root operator.
    sh "$SCRIPT_DIR/prepare-log-node.sh" "$LOG_FORWARD_SOCKET_DIR"
}

prepare_proxy_network "$@" || exit $?
prepare_runtime_log_ingestion "$@" || exit $?

USE_MATRIX_POSTGRES=$(setting USE_MATRIX_POSTGRES)
case "$(printf '%s' "$USE_MATRIX_POSTGRES" | tr '[:upper:]' '[:lower:]')" in
    1|true|yes|on)
        MATRIX_POSTGRES_HOST=$(setting MATRIX_POSTGRES_HOST)
        MATRIX_POSTGRES_PORT=$(setting MATRIX_POSTGRES_PORT)
        MATRIX_POSTGRES_USER=$(setting MATRIX_POSTGRES_USER)
        MATRIX_POSTGRES_PASSWORD=$(setting MATRIX_POSTGRES_PASSWORD)
        MATRIX_POSTGRES_MAIN_DB=$(setting MATRIX_POSTGRES_MAIN_DB)
        MATRIX_POSTGRES_LOG_DB=$(setting MATRIX_POSTGRES_LOG_DB)

        : "${MATRIX_POSTGRES_HOST:=synapse-postgres}"
        : "${MATRIX_POSTGRES_PORT:=5432}"
        : "${MATRIX_POSTGRES_USER:=paas_deployer}"
        : "${MATRIX_POSTGRES_MAIN_DB:=paas_deployer}"
        : "${MATRIX_POSTGRES_LOG_DB:=paas_deployer_logs}"

        MATRIX_DOCKER_NETWORK=$(setting MATRIX_DOCKER_NETWORK)
        MATRIX_POSTGRES_CONTAINER=$(setting MATRIX_POSTGRES_CONTAINER)
        : "${MATRIX_DOCKER_NETWORK:=matrix_matrix}"
        preflight_matrix_postgres_network "$@" || exit $?

        if [ -z "$MATRIX_POSTGRES_PASSWORD" ] || [ "$MATRIX_POSTGRES_PASSWORD" = "replace-with-a-new-random-password" ]; then
            echo "ERROR: Set MATRIX_POSTGRES_PASSWORD in .env before enabling shared PostgreSQL." >&2
            exit 2
        fi

        # Compose environment overrides .env and each service's env_file. Use
        # separate logical databases and a dedicated non-Synapse role.
        export DB_HOST="$MATRIX_POSTGRES_HOST"
        export DB_PORT="$MATRIX_POSTGRES_PORT"
        export DB_NAME="$MATRIX_POSTGRES_MAIN_DB"
        export DB_USER="$MATRIX_POSTGRES_USER"
        export DB_PASSWORD="$MATRIX_POSTGRES_PASSWORD"

        export DEPLOYMENT_LOG_DB_HOST="$MATRIX_POSTGRES_HOST"
        export DEPLOYMENT_LOG_DB_PORT="$MATRIX_POSTGRES_PORT"
        export DEPLOYMENT_LOG_DB_NAME="$MATRIX_POSTGRES_LOG_DB"
        export DEPLOYMENT_LOG_DB_USER="$MATRIX_POSTGRES_USER"
        export DEPLOYMENT_LOG_DB_PASSWORD="$MATRIX_POSTGRES_PASSWORD"

        exec docker compose -f compose.yaml -f compose.matrix-postgres.yaml "$@"
        ;;
    *)
        # Keep the existing local-PostgreSQL deployment as the default.
        exec docker compose -f compose.yaml "$@"
        ;;
esac
." >&2
            fi
        fi
        ;;
esac

# Read one KEY=value from .env without sourcing it as shell code.
# Matrix PostgreSQL passwords should be generated as hex (e.g. openssl rand -hex 32).
dotenv_value() {
    key=$1
    [ -f .env ] || return 0
    awk -v wanted="$key" '
        /^[[:space:]]*#/ { next }
        index($0, "=") > 0 {
            name = substr($0, 1, index($0, "=") - 1)
            if (name == wanted) {
                value = substr($0, index($0, "=") + 1)
                sub(/\r$/, "", value)
                sub(/^[[:space:]]+/, "", value)
                single_quote = sprintf("%c", 39)
                double_quote = sprintf("%c", 34)
                first = substr(value, 1, 1)
                if (first == single_quote) {
                    parsed = ""
                    closed = 0
                    for (i = 2; i <= length(value); i++) {
                        ch = substr(value, i, 1)
                        if (ch == "\\" && substr(value, i + 1, 1) == single_quote) {
                            parsed = parsed single_quote
                            i++
                            continue
                        }
                        if (ch == single_quote) { closed = 1; break }
                        parsed = parsed ch
                    }
                    if (!closed) next
                    value = parsed
                } else if (first == double_quote) {
                    parsed = ""
                    escaped = 0
                    closed = 0
                    for (i = 2; i <= length(value); i++) {
                        ch = substr(value, i, 1)
                        if (escaped) {
                            if (ch == "n") parsed = parsed "\n"
                            else if (ch == "r") parsed = parsed "\r"
                            else if (ch == "t") parsed = parsed "\t"
                            else if (ch == double_quote) parsed = parsed double_quote
                            else if (ch == "\\") parsed = parsed "\\"
                            else parsed = parsed "\\" ch
                            escaped = 0
                            continue
                        }
                        if (ch == "\\") { escaped = 1; continue }
                        if (ch == double_quote) { closed = 1; break }
                        parsed = parsed ch
                    }
                    if (!closed) next
                    value = parsed
                } else {
                    sub(/[[:space:]]+#.*/, "", value)
                }
                found = 1
            }
        }
        END { if (found) print value }
    ' .env
}

setting() {
    key=$1
    value=$(printenv "$key" 2>/dev/null || true)
    if [ -n "$value" ]; then
        printf '%s' "$value"
    else
        dotenv_value "$key"
    fi
}


# Docker SDK reads registry auth from DOCKER_CONFIG/config.json while it builds
# images. The Compose file mounts this host directory read-only into build
# workers; it is deliberately not copied into application runtime containers.
DOCKER_HOST_CONFIG_DIR=$(setting DOCKER_HOST_CONFIG_DIR)
if [ -z "$DOCKER_HOST_CONFIG_DIR" ]; then
    DOCKER_HOST_CONFIG_DIR=${DOCKER_CONFIG:-${HOME:-/root}/.docker}
fi
export DOCKER_HOST_CONFIG_DIR
if [ ! -d "$DOCKER_HOST_CONFIG_DIR" ]; then
    echo "WARNING: Docker config directory '$DOCKER_HOST_CONFIG_DIR' does not exist; private base-image pulls will have no credentials." >&2
fi


# Return the Docker networks attached to a container, one name per line.
container_networks() {
    docker inspect --format '{{range $name, $config := .NetworkSettings.Networks}}{{println $name}}{{end}}' "$1" 2>/dev/null
}

has_network() {
    printf '%s\n' "$2" | grep -F -x -q -- "$1"
}

# MATRIX_POSTGRES_HOST is a DNS name used by Django; it is not necessarily the
# Docker container name. Prefer an explicit container setting, then a direct
# name match, then discover a running container that advertises the host as a
# hostname/network alias.
resolve_postgres_container() {
    if [ -n "$MATRIX_POSTGRES_CONTAINER" ]; then
        docker inspect "$MATRIX_POSTGRES_CONTAINER" >/dev/null 2>&1 || return 1
        printf '%s' "$MATRIX_POSTGRES_CONTAINER"
        return 0
    fi

    if docker inspect "$MATRIX_POSTGRES_HOST" >/dev/null 2>&1; then
        container_running=$(docker inspect --format '{{.State.Running}}' "$MATRIX_POSTGRES_HOST" 2>/dev/null || true)
        if [ "$container_running" = "true" ]; then
            printf '%s' "$MATRIX_POSTGRES_HOST"
            return 0
        fi
    fi

    for container_id in $(docker ps -q); do
        container_aliases=$(docker inspect --format '{{.Name}} {{.Config.Hostname}}{{range .NetworkSettings.Networks}}{{range .Aliases}} {{.}}{{end}}{{end}}' "$container_id" 2>/dev/null || true)
        case " $container_aliases " in
            *" $MATRIX_POSTGRES_HOST "*)
                printf '%s' "$container_id"
                return 0
                ;;
        esac
    done

    return 1
}

# During shared-Postgres starts, make sure Compose connects to the network that
# actually contains the existing PostgreSQL container. This avoids a Django
# restart loop when MATRIX_DOCKER_NETWORK was copied from a different install.
preflight_matrix_postgres_network() {
    compose_command=""
    for arg in "$@"; do
        case "$arg" in
            up|start|restart|run|create) compose_command=$arg; break ;;
        esac
    done
    [ -n "$compose_command" ] || return 0

    postgres_container=$(resolve_postgres_container) || {
        if [ -n "$MATRIX_POSTGRES_CONTAINER" ]; then
            echo "ERROR: Cannot inspect MATRIX_POSTGRES_CONTAINER='$MATRIX_POSTGRES_CONTAINER'." >&2
            echo "Check the exact container name with: docker ps --format '{{.Names}}'" >&2
        else
            echo "ERROR: No running Docker container named '$MATRIX_POSTGRES_HOST' or advertising it as a network alias was found." >&2
            echo "Run: docker ps --format 'table {{.Names}} {{.Status}} {{.Image}}'" >&2
            echo "If the database container has a different name and no '$MATRIX_POSTGRES_HOST' alias, set MATRIX_POSTGRES_CONTAINER in .env to its actual name." >&2
        fi
        return 2
    }

    postgres_networks=$(container_networks "$postgres_container") || {
        echo "ERROR: Cannot read Docker network membership for '$postgres_container'." >&2
        return 2
    }
    if [ -z "$(printf '%s' "$postgres_networks" | tr -d '[:space:]')" ]; then
        echo "ERROR: Docker container '$postgres_container' has no attached network. Make sure the Matrix PostgreSQL container is running." >&2
        return 2
    fi

    case "$MATRIX_DOCKER_NETWORK" in
        bridge|host|none)
            echo "ERROR: MATRIX_DOCKER_NETWORK='$MATRIX_DOCKER_NETWORK' is a special Docker network and does not provide the user-defined network DNS required for '$MATRIX_POSTGRES_HOST'." >&2
            return 2
            ;;
    esac

    if ! has_network "$MATRIX_DOCKER_NETWORK" "$postgres_networks"; then
        synapse_networks=$(container_networks synapse 2>/dev/null || true)
        candidates=""
        for candidate in $postgres_networks; do
            case "$candidate" in bridge|host|none) continue ;; esac
            if [ -n "$synapse_networks" ] && ! has_network "$candidate" "$synapse_networks"; then
                continue
            fi
            candidates="${candidates}${candidates:+
}$candidate"
        done

        candidate_count=$(printf '%s\n' "$candidates" | awk 'NF { count++ } END { print count + 0 }')
        if [ "$candidate_count" -ne 1 ]; then
            echo "ERROR: MATRIX_DOCKER_NETWORK='$MATRIX_DOCKER_NETWORK' does not contain '$MATRIX_POSTGRES_HOST', and the correct shared network is not unambiguous." >&2
            echo "Networks attached to '$MATRIX_POSTGRES_HOST':" >&2
            printf '%s\n' "$postgres_networks" >&2
            if [ -n "$synapse_networks" ]; then
                echo "Networks attached to 'synapse':" >&2
                printf '%s\n' "$synapse_networks" >&2
            fi
            echo "Set MATRIX_DOCKER_NETWORK in .env to the user-defined network shared by the Matrix PostgreSQL container and Synapse." >&2
            return 2
        fi

        MATRIX_DOCKER_NETWORK=$(printf '%s\n' "$candidates" | awk 'NF { print; exit }')
        echo "WARNING: MATRIX_DOCKER_NETWORK did not match '$MATRIX_POSTGRES_HOST'; using detected network '$MATRIX_DOCKER_NETWORK'." >&2
    fi

    if ! docker network inspect "$MATRIX_DOCKER_NETWORK" >/dev/null 2>&1; then
        echo "ERROR: Docker network '$MATRIX_DOCKER_NETWORK' is not present. Start the Matrix Compose project or set MATRIX_DOCKER_NETWORK to its existing network." >&2
        return 2
    fi

    export MATRIX_DOCKER_NETWORK
}

# Prepare the shared reverse-proxy network before Compose creates containers.
# Swarm workloads require an attachable overlay; the standalone Docker runtime
# uses a regular bridge. Keeping this network external preserves it across
# Compose down/up cycles because deployed workloads also depend on it.
prepare_proxy_network() {
    compose_command=
    for arg in "$@"; do
        case "$arg" in
            up|start|restart|create|run)
                compose_command=$arg
                break
                ;;
        esac
    done
    [ -n "$compose_command" ] || return 0

    SWARM_ENABLED=$(setting SWARM_ENABLED)
    : "${SWARM_ENABLED:=1}"
    swarm_state=$(docker info --format '{{.Swarm.LocalNodeState}}' 2>/dev/null || true)
    case "$(printf '%s' "$SWARM_ENABLED" | tr '[:upper:]' '[:lower:]')" in
        1|true|yes|on)
            if [ "$swarm_state" != active ]; then
                echo "ERROR: SWARM_ENABLED is enabled but this Docker node is not an active Swarm node (state=$swarm_state)." >&2
                echo "Restore Swarm manager availability or set SWARM_ENABLED=0 to use the standalone Docker runtime." >&2
                return 2
            fi
            swarm_manager=$(docker info --format '{{.Swarm.ControlAvailable}}' 2>/dev/null || true)
            if [ "$swarm_manager" != true ]; then
                echo "ERROR: SWARM_ENABLED is enabled but this Docker node is not a Swarm manager." >&2
                echo "Run ./scripts/compose.sh on an active Swarm manager." >&2
                return 2
            fi
            expected_driver=overlay
            expected_scope=swarm
            ;;
        0|false|no|off)
            expected_driver=bridge
            expected_scope=local
            ;;
        *)
            echo "ERROR: SWARM_ENABLED must be 0/1, true/false, yes/no, or on/off." >&2
            return 2
            ;;
    esac

    if ! docker network inspect proxy_net >/dev/null 2>&1; then
        if [ "$expected_driver" = overlay ]; then
            create_error=$(docker network create --driver overlay --attachable proxy_net 2>&1) || {
                if ! docker network inspect proxy_net >/dev/null 2>&1; then
                    echo "ERROR: Could not create the shared proxy_net overlay network." >&2
                    printf '%s\n' "$create_error" >&2
                    echo "Check Docker Swarm manager health and overlay/VXLAN connectivity before retrying." >&2
                    return 2
                fi
            }
        else
            create_error=$(docker network create --driver bridge proxy_net 2>&1) || {
                if ! docker network inspect proxy_net >/dev/null 2>&1; then
                    echo "ERROR: Could not create the shared proxy_net bridge network." >&2
                    printf '%s\n' "$create_error" >&2
                    return 2
                fi
            }
        fi
    fi

    actual_driver=$(docker network inspect --format '{{.Driver}}' proxy_net 2>/dev/null || true)
    actual_scope=$(docker network inspect --format '{{.Scope}}' proxy_net 2>/dev/null || true)
    is_internal=$(docker network inspect --format '{{.Internal}}' proxy_net 2>/dev/null || true)
    if [ "$actual_driver" != "$expected_driver" ] || [ "$actual_scope" != "$expected_scope" ] || [ "$is_internal" != false ]; then
        echo "ERROR: proxy_net is incompatible with the selected runtime (driver=$actual_driver scope=$actual_scope internal=$is_internal; expected driver=$expected_driver scope=$expected_scope internal=false)." >&2
        echo "The network is shared with deployed applications and will not be removed automatically. Inspect it with: docker network inspect proxy_net" >&2
        return 2
    fi

    if [ "$expected_driver" = overlay ]; then
        attachable=$(docker network inspect --format '{{.Attachable}}' proxy_net 2>/dev/null || true)
        [ "$attachable" = true ] || {
            echo "ERROR: proxy_net is an overlay network but is not attachable." >&2
            echo "Because deployed applications may use this network, recreate it only after safely moving/removing its attached workloads." >&2
            return 2
        }
    fi
}

# Prepare the external runtime-log network for Compose. Swarm uses an
# attachable overlay; standalone Docker uses an internal bridge. The web
# service always references this external network, even when collection is off.
prepare_runtime_log_ingestion() {
    compose_command=
    for arg in "$@"; do
        case "$arg" in
            up|start|restart|create|run|logs|ps|stop|down)
                compose_command=$arg
                break
                ;;
        esac
    done
    [ -n "$compose_command" ] || return 0

    [ -f .env ] || {
        echo "ERROR: .env is required. Copy .env.example to .env first." >&2
        return 2
    }

    LOG_INGEST_ENABLED=$(setting LOG_INGEST_ENABLED)
    : "${LOG_INGEST_ENABLED:=1}"
    SWARM_ENABLED=$(setting SWARM_ENABLED)
    : "${SWARM_ENABLED:=1}"
    swarm_state=$(docker info --format '{{.Swarm.LocalNodeState}}' 2>/dev/null || true)

    case "$(printf '%s' "$SWARM_ENABLED" | tr '[:upper:]' '[:lower:]'):$swarm_state" in
        1:active|true:active|yes:active|on)
            runtime_mode=swarm
            expected_driver=overlay
            profile=runtime-logs
            ;;
        *)
            runtime_mode=docker
            expected_driver=bridge
            profile=docker-logs
            ;;
    esac

    case "$(printf '%s' "$LOG_INGEST_ENABLED" | tr '[:upper:]' '[:lower:]')" in
        1|true|yes|on)
            case ",${COMPOSE_PROFILES:-}," in
                *,${profile},*) ;;
                ,,) COMPOSE_PROFILES=$profile ;;
                *) COMPOSE_PROFILES="${COMPOSE_PROFILES},${profile}" ;;
            esac
            export COMPOSE_PROFILES
            ;;
    esac

    # Read-only/lifecycle commands must not create networks, credentials, or
    # host socket directories as a side effect.
    case "$compose_command" in
        logs|ps|stop|down) return 0 ;;
    esac

    LOG_INGEST_NETWORK=$(setting LOG_INGEST_NETWORK)
    : "${LOG_INGEST_NETWORK:=deploy_log_ingest}"
    printf '%s' "$LOG_INGEST_NETWORK" | grep -Eq '^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$' || {
        echo "ERROR: Invalid LOG_INGEST_NETWORK name." >&2
        return 2
    }
    export LOG_INGEST_NETWORK

    # The network is required by the web service even when log collection is
    # disabled, so it is intentionally prepared before checking the feature flag.
    if ! docker network inspect "$LOG_INGEST_NETWORK" >/dev/null 2>&1; then
        if [ "$expected_driver" = "overlay" ]; then
            docker network create --driver overlay --attachable --internal "$LOG_INGEST_NETWORK" >/dev/null
        else
            docker network create --driver bridge --internal "$LOG_INGEST_NETWORK" >/dev/null
        fi
    fi

    actual_driver=$(docker network inspect --format '{{.Driver}}' "$LOG_INGEST_NETWORK" 2>/dev/null || true)
    is_internal=$(docker network inspect --format '{{.Internal}}' "$LOG_INGEST_NETWORK" 2>/dev/null || true)
    if [ "$actual_driver" != "$expected_driver" ] || [ "$is_internal" != "true" ]; then
        echo "ERROR: $LOG_INGEST_NETWORK must be an internal $expected_driver network (driver=$actual_driver internal=$is_internal)." >&2
        return 2
    fi
    if [ "$expected_driver" = "overlay" ]; then
        attachable=$(docker network inspect --format '{{.Attachable}}' "$LOG_INGEST_NETWORK" 2>/dev/null || true)
        [ "$attachable" = "true" ] || {
            echo "ERROR: $LOG_INGEST_NETWORK must be attachable." >&2
            return 2
        }
    fi

    # Standalone Docker keeps the legacy Engine API collector and does not
    # need the Fluentd Unix socket or an ingestion credential.
    [ "$runtime_mode" = "swarm" ] || return 0
    case "$(printf '%s' "$LOG_INGEST_ENABLED" | tr '[:upper:]' '[:lower:]')" in
        1|true|yes|on) ;;
        *) return 0 ;;
    esac

    LOG_FORWARD_SOCKET_PATH=$(setting LOG_FORWARD_SOCKET_PATH)
    : "${LOG_FORWARD_SOCKET_PATH:=/run/passdeployer-logs/forward.sock}"
    case "$LOG_FORWARD_SOCKET_PATH" in
        /run/*/*.sock) ;;
        *)
            echo "ERROR: LOG_FORWARD_SOCKET_PATH must be a .sock path under /run." >&2
            return 2
            ;;
    esac
    LOG_FORWARD_SOCKET_DIR=$(dirname "$LOG_FORWARD_SOCKET_PATH")
    export LOG_FORWARD_SOCKET_PATH LOG_FORWARD_SOCKET_DIR

    LOG_INGEST_SHARED_TOKEN=$(setting LOG_INGEST_SHARED_TOKEN)
    if [ -z "$LOG_INGEST_SHARED_TOKEN" ]; then
        command -v openssl >/dev/null 2>&1 || {
            echo "ERROR: openssl is required to generate LOG_INGEST_SHARED_TOKEN." >&2
            return 2
        }
        LOG_INGEST_SHARED_TOKEN=$(openssl rand -hex 32)
        [ -n "$LOG_INGEST_SHARED_TOKEN" ] || {
            echo "ERROR: Could not generate LOG_INGEST_SHARED_TOKEN." >&2
            return 2
        }

        # Use a temporary file beside .env so replacement remains atomic.
        token_file=$(mktemp .env.XXXXXX)
        if ! awk -v token="$LOG_INGEST_SHARED_TOKEN" '
            /^LOG_INGEST_SHARED_TOKEN=/ {
                if (!replaced) print "LOG_INGEST_SHARED_TOKEN=" token
                replaced = 1
                next
            }
            { print }
            END { if (!replaced) print "LOG_INGEST_SHARED_TOKEN=" token }
        ' .env > "$token_file"; then
            rm -f "$token_file"
            echo "ERROR: Could not update LOG_INGEST_SHARED_TOKEN in .env." >&2
            return 2
        fi
        chmod 600 "$token_file"
        mv "$token_file" .env
        chmod 600 .env
        echo "Generated LOG_INGEST_SHARED_TOKEN in .env."
    fi
    export LOG_INGEST_SHARED_TOKEN

    # This helper handles privilege elevation itself when invoked by a
    # non-root operator.
    sh "$SCRIPT_DIR/prepare-log-node.sh" "$LOG_FORWARD_SOCKET_DIR"
}

prepare_proxy_network "$@" || exit $?
prepare_runtime_log_ingestion "$@" || exit $?

USE_MATRIX_POSTGRES=$(setting USE_MATRIX_POSTGRES)
case "$(printf '%s' "$USE_MATRIX_POSTGRES" | tr '[:upper:]' '[:lower:]')" in
    1|true|yes|on)
        MATRIX_POSTGRES_HOST=$(setting MATRIX_POSTGRES_HOST)
        MATRIX_POSTGRES_PORT=$(setting MATRIX_POSTGRES_PORT)
        MATRIX_POSTGRES_USER=$(setting MATRIX_POSTGRES_USER)
        MATRIX_POSTGRES_PASSWORD=$(setting MATRIX_POSTGRES_PASSWORD)
        MATRIX_POSTGRES_MAIN_DB=$(setting MATRIX_POSTGRES_MAIN_DB)
        MATRIX_POSTGRES_LOG_DB=$(setting MATRIX_POSTGRES_LOG_DB)

        : "${MATRIX_POSTGRES_HOST:=synapse-postgres}"
        : "${MATRIX_POSTGRES_PORT:=5432}"
        : "${MATRIX_POSTGRES_USER:=paas_deployer}"
        : "${MATRIX_POSTGRES_MAIN_DB:=paas_deployer}"
        : "${MATRIX_POSTGRES_LOG_DB:=paas_deployer_logs}"

        MATRIX_DOCKER_NETWORK=$(setting MATRIX_DOCKER_NETWORK)
        MATRIX_POSTGRES_CONTAINER=$(setting MATRIX_POSTGRES_CONTAINER)
        : "${MATRIX_DOCKER_NETWORK:=matrix_matrix}"
        preflight_matrix_postgres_network "$@" || exit $?

        if [ -z "$MATRIX_POSTGRES_PASSWORD" ] || [ "$MATRIX_POSTGRES_PASSWORD" = "replace-with-a-new-random-password" ]; then
            echo "ERROR: Set MATRIX_POSTGRES_PASSWORD in .env before enabling shared PostgreSQL." >&2
            exit 2
        fi

        # Compose environment overrides .env and each service's env_file. Use
        # separate logical databases and a dedicated non-Synapse role.
        export DB_HOST="$MATRIX_POSTGRES_HOST"
        export DB_PORT="$MATRIX_POSTGRES_PORT"
        export DB_NAME="$MATRIX_POSTGRES_MAIN_DB"
        export DB_USER="$MATRIX_POSTGRES_USER"
        export DB_PASSWORD="$MATRIX_POSTGRES_PASSWORD"

        export DEPLOYMENT_LOG_DB_HOST="$MATRIX_POSTGRES_HOST"
        export DEPLOYMENT_LOG_DB_PORT="$MATRIX_POSTGRES_PORT"
        export DEPLOYMENT_LOG_DB_NAME="$MATRIX_POSTGRES_LOG_DB"
        export DEPLOYMENT_LOG_DB_USER="$MATRIX_POSTGRES_USER"
        export DEPLOYMENT_LOG_DB_PASSWORD="$MATRIX_POSTGRES_PASSWORD"

        exec docker compose -f compose.yaml -f compose.matrix-postgres.yaml "$@"
        ;;
    *)
        # Keep the existing local-PostgreSQL deployment as the default.
        exec docker compose -f compose.yaml "$@"
        ;;
esac
