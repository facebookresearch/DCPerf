#!/bin/bash
# Copyright (c) Meta Platforms, Inc. and affiliates.
#
# This source code is licensed under the MIT license found in the
# LICENSE file in the root directory of this source tree.

# Abs path of benchmarks/django_workload/bin
SCRIPT_ROOT="$(dirname "$(readlink -f "$0")")"
# Abs path to DCPerf root
BENCHPRESS_ROOT="$(readlink -f "${SCRIPT_ROOT}/../../..")"
export DJANGO_PKG_SRC_ROOT="${BENCHPRESS_ROOT}/packages/django_workload/srcs"
DJANGO_SERVER_ROOT="$(readlink -f "${SCRIPT_ROOT}/../django-workload/django-workload")"
CPYTHON_PATH="${DJANGO_SERVER_ROOT}/Python-3.14.2/python-build"
CINDER_PATH="${DJANGO_SERVER_ROOT}/cinder/cinder-build"
MEMCACHED_PID=
CASSANDRA_PID=
CLEANUP_REQS=0
TABLE_NAMES="bundle_entry_model bundle_seen_model feed_entry_model inbox_entries user_model"
CASSANDRA_DATA_PATH="/data/cassandra/data"
KEY_SPACE_NAME="db"
BREAKDOWN_FOLDER="${SCRIPT_ROOT}/.."

# Source runtime breakdown utilities
# shellcheck disable=SC1091
source "${BENCHPRESS_ROOT}/packages/common/runtime_breakdown_utils.sh"

if [ -z "$JAVA_HOME" ]; then
  _JAVA_HOME="$("${BENCHPRESS_ROOT}"/packages/common/find_java_home.py)"
  export JAVA_HOME="${_JAVA_HOME}"
  echo "JAVA_HOME is not set, so setting it to ${JAVA_HOME}."
fi


# Helper function to find and kill process using a specific port
# Defined outside cleanup() so it can be used globally
kill_process_on_port() {
  local port=$1
  local service_name=$2

  # Use ss (socket statistics) instead of lsof - much faster and doesn't hang
  local pid
  pid=$(ss -tlnp 2>/dev/null | grep ":${port} " | grep -oP 'pid=\K[0-9]+' | head -1 || echo "")

  # Fallback to fuser if ss doesn't find it
  if [ -z "$pid" ]; then
    pid=$(fuser "${port}/tcp" 2>/dev/null | awk '{print $1}' || echo "")
  fi

  if [ -n "$pid" ]; then
    echo "Stopping ${service_name} on port ${port} (PID: ${pid})..."
    kill "$pid" 2>/dev/null || true
    sleep 0.5

    # Force kill if still running
    if kill -0 "$pid" 2>/dev/null; then
      echo "Force killing ${service_name} (PID: ${pid})..."
      kill -9 "$pid" 2>/dev/null || true
    fi
  fi
}

# shellcheck disable=SC2317
cleanup() {
  echo "Stopping services ..."
  cd "${SCRIPT_ROOT}/.." || exit 1

  # Stop django-workload (send INT for graceful shutdown)
  if [ -f uwsgi.pid ]; then
    echo "Stopping uwsgi gracefully"
    kill -INT "$(cat uwsgi.pid)" 2>/dev/null || true

    # Wait for uwsgi to shutdown gracefully
    local retries=10
    while [ -f uwsgi.pid ] && [ "$retries" -gt 0 ]; do
      sleep 1
      retries=$((retries - 1))
    done

    # Force kill if still running
    if [ -f uwsgi.pid ]; then
      echo "Force killing uwsgi"
      kill -9 "$(cat uwsgi.pid)" 2>/dev/null || true
      rm -f uwsgi.pid
    fi
  fi

  # Stop start_loadbalanced_server.py process
  LOADBALANCER_PID="$(pgrep -f 'start_loadbalanced_server.py')"
  if [ -n "$LOADBALANCER_PID" ]; then
    echo "Stopping load balancer (PID: $LOADBALANCER_PID)"
    kill -TERM "$LOADBALANCER_PID" || true
    # Wait a bit for graceful shutdown
    sleep 5
    # Force kill if still running
    if kill -0 "$LOADBALANCER_PID" 2>/dev/null; then
      echo "Force killing load balancer (PID: $LOADBALANCER_PID)"
      kill -9 "$LOADBALANCER_PID" || true
    fi
  fi

  # Stop Django HAProxy load balancer (listening on port 8000)
  echo "Stopping Django HAProxy load balancer on port 8000..."
  kill_process_on_port 8000 "Django HAProxy"

  # Stop Thrift servers and HAProxy using port-based process discovery
  THRIFT_DIR="${SCRIPT_ROOT}/../django-workload/django-workload/django_workload/thrift"
  HAPROXY_FRONTEND_PORT=9090

  # Stop HAProxy load balancer (listening on port 9090)
  echo "Stopping HAProxy Thrift load balancer..."
  kill_process_on_port "$HAPROXY_FRONTEND_PORT" "HAProxy"
  rm -f "${THRIFT_DIR}/haproxy_thrift.pid" 2>/dev/null || true

  # Stop Thrift backend servers (use ports from PID file)
  if [ -f "${THRIFT_DIR}/thrift_servers.pids" ]; then
    echo "Stopping Thrift backend servers..."

    # Extract unique ports from PID file
    while IFS=: read -r pid port; do
      if [ -n "$port" ]; then
        kill_process_on_port "$port" "Thrift server"
      fi
    done < "${THRIFT_DIR}/thrift_servers.pids"

    rm -f "${THRIFT_DIR}/thrift_servers.pids" 2>/dev/null || true
  fi

  # Fallback: Use pgrep to find any remaining thrift_server.py or haproxy processes
  # in case they're not bound to ports yet or lsof failed
  # THRIFT_PIDS=$(pgrep -f "thrift_server.py" 2>/dev/null || echo "")
  # if [ -n "$THRIFT_PIDS" ]; then
  #   echo "Cleaning up remaining Thrift server processes via pgrep: $THRIFT_PIDS"
  #   echo "$THRIFT_PIDS" | xargs -r kill 2>/dev/null || true
  #   sleep 0.5
  #   echo "$THRIFT_PIDS" | xargs -r kill -9 2>/dev/null || true
  # fi

  # HAPROXY_PIDS=$(pgrep -f "haproxy.*haproxy_thrift.cfg" 2>/dev/null || echo "")
  # if [ -n "$HAPROXY_PIDS" ]; then
  #   echo "Cleaning up remaining HAProxy processes via pgrep: $HAPROXY_PIDS"
  #   echo "$HAPROXY_PIDS" | xargs -r kill 2>/dev/null || true
  #   sleep 0.5
  #   echo "$HAPROXY_PIDS" | xargs -r kill -9 2>/dev/null || true
  # fi

  # Stop memcached using PID file
  if [ -f memcached.pid ]; then
    MEMCACHED_PID="$(cat memcached.pid)"
    echo "Stopping memcached (PID: $MEMCACHED_PID)"
    kill "$MEMCACHED_PID" 2>/dev/null || true

    # Wait briefly for graceful shutdown
    sleep 1

    # Force kill if still running
    if kill -0 "$MEMCACHED_PID" 2>/dev/null; then
      echo "Force killing memcached (PID: $MEMCACHED_PID)"
      kill -9 "$MEMCACHED_PID" 2>/dev/null || true
    fi

    rm -f memcached.pid
  elif [ -n "$MEMCACHED_PID" ]; then
    # Fallback to variable if PID file doesn't exist
    echo "Stopping memcached (PID: $MEMCACHED_PID)"
    kill "$MEMCACHED_PID" 2>/dev/null || true
  fi

  # Stop Cassandra using PID file
  if [ -f cassandra.pid ]; then
    CASS_PID="$(cat cassandra.pid)"
    echo "Stopping cassandra (PID: $CASS_PID)"
    kill -TERM "$CASS_PID" 2>/dev/null || true

    # Wait for Cassandra to shutdown gracefully
    local retries=10
    while kill -0 "$CASS_PID" 2>/dev/null && [ "$retries" -gt 0 ]; do
      sleep 1
      retries=$((retries - 1))
    done

    # Force kill if still running
    if kill -0 "$CASS_PID" 2>/dev/null; then
      echo "Force killing Cassandra (PID: $CASS_PID)"
      kill -9 "$CASS_PID" 2>/dev/null || true
    fi

    rm -f cassandra.pid
  fi

  # Kill wrk
  WRK_PID="$(pgrep wrk)"
  [ -n "$WRK_PID" ] && { echo "Killing wrk"; kill -9 "$WRK_PID" 2>/dev/null || true; }

  echo "Done"
  if [ "$CLEANUP_REQS" -gt 0 ]; then
    exit
  fi
  CLEANUP_REQS=$((CLEANUP_REQS + 1))
}


trap 'cleanup' ERR EXIT SIGINT SIGTERM

check_port_available() {
  local port=$1
  local port_name=$2

  # Only check for LISTENING sockets — use ss -tln (not ss -tan which
  # also matches TIME_WAIT/CLOSE_WAIT sockets that don't block binding).
  # With SO_REUSEADDR, TIME_WAIT sockets won't prevent binding.
  local pid
  pid=$(ss -tlnp | grep ":${port} " | grep -oP 'pid=\K[0-9]+' | head -1)

  if [ -n "$pid" ]; then
    echo "ERROR: Port ${port} (${port_name}) has an active LISTENING socket!"
    echo "ERROR: Process with PID ${pid} is actively listening on port ${port}"
    ps -p "$pid" -o pid,cmd 2>/dev/null || true
    return 1
  fi

  return 0
}

check_port_range_available() {
  local base_port=$1
  local num_workers=$2
  local lb_port=8000
  local stats_port=$3
  local worker_transport=${4:-tcp}

  echo "Checking port availability..."

  # Check load balancer port
  if ! check_port_available "$lb_port" "Load Balancer"; then
    return 1
  fi

  # Check stats port
  if ! check_port_available "$stats_port" "HAProxy Stats"; then
    return 1
  fi

  # Unix socket worker mode does not reserve one TCP port per worker.
  if [ "${worker_transport}" != "unix" ]; then
    # Check worker ports (base_port to base_port + num_workers - 1)
    for ((i=0; i<num_workers; i++)); do
      local port=$((base_port + i))
      if ! check_port_available "$port" "Worker $((i+1))"; then
        return 1
      fi
    done
  fi

  echo "All required ports are available."
  return 0
}

show_help() {
cat <<EOF
Usage: ${0##*/} [-h] [-r role] [-w number of workers] [-i number of iterations] \
[-d duration of workload] [-p number of repetitions] [-l siege logfile path] \
[-s urls path] [-c cassandra host ip] [-S skip database setup] [-L snapshot loading] \
[-t snapshot taking] [--interpreter cpython|cinder] [--base-port port] [-T stats port] \
[--worker-transport unix|tcp] [--thrift-server-workers num] [--use-async 0|1] \
[--use-jit 0|1] [--skip-datagen 0|1] [--warmup-duration duration]

Proxy shell script to executes django-workload benchmark
    -r          role (clientserver, client, server or db, default is clientserver)
    -h          display this help and exit
For role "server", "clientserver":
    -w          number of server workers (default: auto; pass 0 for auto)
    -c          ip address of the cassandra server (required)
    --interpreter
                python interpreter to use (cpython or cinder, default is cpython)
    --base-port
                base port for Proxygen workers when --worker-transport=tcp (default 16668)
    --worker-transport
                backend transport for Proxygen workers (unix or tcp, default unix)
    -T          HAProxy stats port (default 8001)
    --use-async
                set to 1 to enable async mode with load balancing (default 1)
    --use-jit   set to a positive number to enable JIT (Cinder on x86 only).
                If enabled, sets PYTHONJIT environment variables. (default 0)
    --skip-datagen
                set to 1 to skip data generation and use existing data (default 0)
    --warmup-duration
                run the workload for this duration before the measured iterations
                (e.g. 60S; default disabled)
    -L          when provided snapshot loading is enabled, meaning that the database is loaded from a snapshot stored in the specifed path (default disabled)
    -t          when provided snapshot taking is enabled, meaning that the a snapshot of the generetaed database will be stored in the specifed path (default disabled)
    -S          skip the database setup and use the snapshot stored in the Cassandra data directory (default disabled)

For role "client", "clientserver":
    -x          number of client workers (default: auto; pass 0 for auto)
    -i          number of iterations (default 7)
    -p          run each iteration of benchmark for fixed repetitions rather
                than certain amount of time. If this is set to a positive
                number, it will override "-d"
    -d          duration of django-workload benchmark (e.g. 2M)
    -l          path to log siege output to
    -s          source or path to get urls from
For role "client":
    -z          ip address of the django server (required when role is 'client', default is ::1)
For role "db":
    -y          number of cassandra concurrent writes (default 128)
    --cassandra-heap
                cassandra JVM heap size, e.g. 2G or 512M. Sets -Xms/-Xmx to
                this value and -Xmn to a quarter of it, overriding conf/jvm.options
                (default: unset, i.e. use conf/jvm.options unchanged)
    -b          ip address that cassandra will bind to (default to the first IP from "hostname -i": $(hostname -i))
    --thrift-server-workers
                number of thrift server workers (default: auto; pass 0 for auto)

Auto workers: max(1, min(nproc, floor(MemAvailable in GiB))), sampled before
starting services. Positive worker counts override automatic sizing.

EOF
}

collect_perf_record() {
    sleep 30
    if [ -f "perf.data" ]; then
        return 0
    fi
    perf record -a -g -- sleep 5 >> /tmp/perf-record.log 2>&1
}

default_worker_count() {
  awk -v cpus="$(nproc)" '
    $1 == "MemAvailable:" {
      workers = int($2 / 1048576)
      if (workers > cpus) workers = cpus
      if (workers < 1) workers = 1
      print workers
      found = 1
      exit
    }
    END { if (!found) exit 1 }
  ' /proc/meminfo
}

run_benchmark() {
  local _num_workers=$1
  local _duration="$2"
  local _siege_logs_path="$3"
  local _urls_path="$4"
  local iterations="$5"
  local reps="$6"
  local breakdown_file="${7:-}"
  local breakdown_args=()
  if [ -n "$breakdown_file" ]; then
    breakdown_args=(--breakdown-file "$breakdown_file")
  fi

  cd "${SCRIPT_ROOT}/../django-workload/client" || exit
  ./gen-urls-file

  if [ "${DCPERF_PERF_RECORD}" = 1 ] && ! [ -f "perf.data" ]; then
      collect_perf_record &
  fi

  # Use 5x connections vs threads to increase pipeline depth and CPU utilization
  local _wrk_connections
  _wrk_connections=${WRK_CONNECTIONS:-$(( _num_workers * 5 ))}
  WORKERS="$_num_workers" \
  WRK_CONNECTIONS="$_wrk_connections" \
  DURATION="$_duration" \
  LOG="$_siege_logs_path" \
  SOURCE="$_urls_path" \
  BASE_URL="http://localhost:8000" \
  python3 ./run-wrk -i "${iterations}" -r "${reps}" "${breakdown_args[@]}"
}

load_snapshot(){
  extra_options="-h ${cassandra_addr_IPV6}" # the IPV^ is essential for the standlone version, wehre we pass IPV4 version as cassandra_IP. This line is equievalnet to this :extra_options="-h ::FFFF:127.0.0.1
  #https://docs.datastax.com/en/cassandra-oss/3.0/cassandra/operations/opsBackupSnapshotRestore.html
  # for nodetool V3 there is no import command. So, according to the mentioned documentaion, we need to copy the snapshot files to the corresponding table folders
  echo "Loading snapshot from ${snapshot_dir} to ${CASSANDRA_DATA_PATH}/${KEY_SPACE_NAME} "
  source_directory=${snapshot_dir}
  dest_directory=${CASSANDRA_DATA_PATH}/${KEY_SPACE_NAME}

  # Check if destination directory exists
  if [ ! -d "$source_directory" ]; then
    echo "Error: $source_directory does not exist"
    exit 1
  fi

  # For each table, check if there's a directory in source_directory that starts with the table name
  # If so, copy its content to the corresponding directory in dest_directory
  for table in ${TABLE_NAMES}; do
    # Find directories in source_directory that start with the table name
    for src_dir in "${source_directory}"/"${table}"*/; do
      if [ -d "$src_dir" ]; then
        # Find the corresponding directory in dest_directory
        for dst_dir in "${dest_directory}"/"${table}"*/; do
          if [ -d "$dst_dir" ]; then
            echo "Copying content from ${src_dir} to ${dst_dir}"
            cp -rf "${src_dir}"* "${dst_dir}" || \
              echo "Failed to copy from ${src_dir} to ${dst_dir}"
          fi
        done
      fi
    done
  done

  # Loop through each table in TABLE_NAMES and refresh it
  #echo "Refreshing tables in ${KEY_SPACE_NAME}..."
  for table in ${TABLE_NAMES}; do
    #echo "Refreshing table: ${table}"
    # shellcheck disable=SC2086
    "${BENCHPRESS_ROOT}"/benchmarks/django_workload/apache-cassandra/bin/nodetool \
      ${extra_options} refresh -- "${KEY_SPACE_NAME}" "${table}" || exit 1
  done
  # The documentation says that the node should be restarted but it is not necessary and the node frrezes sometimes if we restart it, So for now the restart code is commented until we are sure that the restart is unecessary
  #pgrep -f cassandra | xargs kill
  #./apache-cassandra/bin/cassandra -R -f -p cassandra.pid > cassandra.log 2>&1 & #Send to the background doese not work this way
  #wait_for_cassandra_to_start


  echo "End of loading snapshot ..."
}
wait_for_cassandra_to_start() {
   # Wait for cassandra to start
  retries=60
  if [ -n "$1" ]; then
    check_addr="$1"
  else
    check_addr="${cassandra_addr}"
  fi

  if ! nc -z "${check_addr}" 9042; then
    echo "Waiting for Cassandra to start by checking ${check_addr}:9042..."
    while ! nc -z "${check_addr}" 9042; do
      sleep 1
      retries=$((retries-1))
      if [[ "$retries" -le 0 ]]; then
        echo "Cassandra could not start."
        exit 1
      fi
    done
    echo "Cassandra is ready."
  fi
}

wait_for_thrift_servers_to_start() {
   # Wait for Thrift servers to start (check load balancer on port 9090)
  retries=30
  if ! nc -z localhost 9090; then
    echo "Waiting for Thrift load balancer to start..."
    while ! nc -z localhost 9090; do
      sleep 1
      retries=$((retries-1))
      if [[ "$retries" -le 0 ]]; then
        echo "Thrift load balancer could not start."
        exit 1
      fi
    done
    echo "Thrift load balancer is ready."
  fi
}

take_snapshot(){
  snapshot_name=$(basename "${snapshot_dir}")
  for table_dir in "${CASSANDRA_DATA_PATH}/${KEY_SPACE_NAME}"/*/; do
    # The nodetool returns an error if the snapshot already exists, so we have to remove the existing one
    if [ -d "${table_dir}snapshots/${snapshot_name}" ]; then
      echo "The ${snapshot_name} exists in the ${CASSANDRA_DATA_PATH}/${KEY_SPACE_ANEM}. So, we are removing it to take a new snashopt"
      rm -rf "${table_dir}snapshots/${snapshot_name}"
    fi
  done
  echo "Taking snapshot ..."

  #extra_options="-h ::FFFF:127.0.0.1 -p 7199" # the documention says this port should be used, but it did not work
  #extra_options="-h ::FFFF:127.0.0.1 -p 9042" # this port also is tried, but it did not work
  extra_options="-h ${cassandra_addr_IPV6}"
  command_options="-t ${snapshot_name}"
  # Our nodetool is v3, so unfortunately the new nodetool commands for taking a snapshot and importing a snapshot does not work, so we need to use the following commands based on the following documentation
  #https://docs.datastax.com/en/cassandra-oss/3.0/cassandra/operations/opsBackupTakesSnapshot.html
  # shellcheck disable=SC2086
  "${BENCHPRESS_ROOT}"/benchmarks/django_workload/apache-cassandra/bin/nodetool \
    ${extra_options} cleanup "${KEY_SPACE_NAME}" || exit 1
  # shellcheck disable=SC2086
  "${BENCHPRESS_ROOT}"/benchmarks/django_workload/apache-cassandra/bin/nodetool \
    ${extra_options} snapshot "${KEY_SPACE_NAME}" "${command_options}" || exit 1


  # The snapshot taken by the nodetool is scattered among several directories and has no option for storing in a user specified folder
  # So, we need to collect all the folders of a snapshot that the nodetool creates and move it to a user specifed path or the default path
  # This way, the snapshot will be stored in one folder that can easily be moved and be reused
  # Copy snapshot files to a new directory
  for table_dir in "${CASSANDRA_DATA_PATH}/${KEY_SPACE_NAME}"/*/; do
    table_dir_name=$(basename "${table_dir}")
    mkdir -p "${snapshot_dir}/${table_dir_name}" || exit 1
    cp -rf "${table_dir}snapshots/${snapshot_name}"/* "${snapshot_dir}/${table_dir_name}/" || exit 1
  done
  echo "The snapshot is stored in ${snapshot_dir} "
}

start_thrift_servers() {
  # Start Thrift RPC server with load balancer
  echo "Starting Thrift RPC server with load balancer..."
  export FBTHRIFT_PREFIX="${SCRIPT_ROOT}/../proxygen/proxygen/_build/deps"
  export NUM_SERVERS="$1"
  cd "${SCRIPT_ROOT}/../django-workload/django-workload/django_workload/thrift" || exit 1
  bash manage_servers.sh start --with-haproxy

  # Wait for Thrift servers to start
  wait_for_thrift_servers_to_start
}

start_cassandra() {
  cd "${SCRIPT_ROOT}/.." || exit 1
  # Set the listening address
  local cassandra_concur_writes="$1"
  local cassandra_bind_addr="$2"
  if [ "$cassandra_concur_writes" -le 0 ] || [ -z "$cassandra_concur_writes" ]; then
    cassandra_concur_writes=128
  fi

  CASSANDRA_YAML="./apache-cassandra/conf/cassandra.yaml"
  if [ -z "$cassandra_bind_addr" ] || [ "$cassandra_bind_addr" = "default" ]; then
    HOST_IP="$(hostname -i | awk '{print $1}')"
  else
    HOST_IP="$cassandra_bind_addr"
  fi
  sed "s/__HOST_IP__/${HOST_IP}/g" < ${CASSANDRA_YAML}.template > ${CASSANDRA_YAML}.tmp
  sed "s/__CONCUR_WRITES__/${cassandra_concur_writes}/g" < \
    ${CASSANDRA_YAML}.tmp > ${CASSANDRA_YAML}.tmp2
  mv -f "${CASSANDRA_YAML}.tmp2" "${CASSANDRA_YAML}"

  # Start Cassandra in the background and capture its PID
  ./apache-cassandra/bin/cassandra -R -f > cassandra.log 2>&1 &
  CASSANDRA_PID=$!

  # Write PID to file for cleanup() function
  echo "$CASSANDRA_PID" > cassandra.pid

  echo "Cassandra started with PID: $CASSANDRA_PID"

  wait "${CASSANDRA_PID}"
}

start_django_server() {
  local cassandra_addr=$1
  local num_server_workers=$2
  local interpreter=${3:-cpython}
  local use_async=${4:-0}
  local use_jit=${5:-0}
  local worker_transport=${6:-unix}

  # Export FBTHRIFT_PREFIX for thrift Python bindings
  export FBTHRIFT_PREFIX="${SCRIPT_ROOT}/../proxygen/proxygen/_build/deps"

  # Enable JIT if requested (Cinder only)
  if [ "${use_jit}" -ge 1 ] && [ "${interpreter}" = "cinder" ]; then
    echo "Enabling Cinder JIT (CinderX)..."
    export PYTHONJITALL=1
    export PYTHONJITLOGFILE=/tmp/cinder-jit.log
    export PYTHONJITDUMPSTATS=1
  fi

  # Export FBTHRIFT_PREFIX for thrift Python bindings
  export FBTHRIFT_PREFIX="${SCRIPT_ROOT}/../proxygen/proxygen/_build/deps"

  # Start Memcached
  cd "${SCRIPT_ROOT}/.." || exit 1
  ./django-workload/services/memcached/run-memcached > memcached.log 2>&1 &

  MEMCACHED_PID=$!
  echo "$MEMCACHED_PID" > memcached.pid
  echo "Started memcached with PID: $MEMCACHED_PID"

  # Start django-workload
  # Set the cassandra ip in django config file
  cd "${SCRIPT_ROOT}/../django-workload/django-workload" || exit 1
  CLUSTER_SETTING="cluster_settings.py"
  sed -e "s/__CASSANDRA_DB_ADDR__/${cassandra_addr}/g" \
      < ${CLUSTER_SETTING}.template > ${CLUSTER_SETTING}.tmp
  mv -f "${CLUSTER_SETTING}.tmp" "${CLUSTER_SETTING}"

  # Select the appropriate virtual environment based on interpreter
  local venv_dir="venv_${interpreter}"
  echo "Using Python interpreter: ${interpreter}"

  local python_libs=""
  if [ "${interpreter}" = "cinder" ]; then
    python_libs="${CINDER_PATH}/lib"
  elif [ "${interpreter}" = "cpython" ]; then
    python_libs="${CPYTHON_PATH}/lib"
  fi

  # shellcheck disable=SC1090,SC1091
  source "${DJANGO_SERVER_ROOT}/${venv_dir}/bin/activate"

  wait_for_cassandra_to_start "${cassandra_addr}"

  # Create database schema
  export PYTHONPATH="${SCRIPT_ROOT}/../django-workload/django-workload/"
  export LD_LIBRARY_PATH=${SCRIPT_ROOT}/../django-workload/django-workload/:\
${SCRIPT_ROOT}/../proxygen/staging/lib:\
${SCRIPT_ROOT}/../proxygen/proxygen/_build/deps/lib:\
${SCRIPT_ROOT}/../proxygen/proxygen/_build/deps/lib64:\
${python_libs}${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}
  echo "Setting LD_LIBRARY_PATH to '${LD_LIBRARY_PATH}'"
    if [ "$load_a_snapshot" = true ]; then
      #DJANGO_SETTINGS_MODULE=cluster_settings ./${venv_dir}/bin/django-admin flush
      load_snapshot
      # we need to restart Cassandra after loaing an snapshot
      echo "Cassandra is loaded using the snapshot"
    fi

    # Re-generate the database if not found one
    if [ "$skip_data_setup" = true ] && [ -z "$(find \
         "${CASSANDRA_DATA_PATH}/${KEY_SPACE_NAME}" -name '*-Data.db' -print -quit 2>/dev/null)" ]; then
      echo "skip-data-setup requested but keyspace ${KEY_SPACE_NAME} is missing; generating the database this run"
      skip_data_setup=false
    fi

    if [ "$skip_data_setup" = false ] && ! [ "${SKIP_DATAGEN}" = 1 ]; then
      echo "Generating database "
      DJANGO_SETTINGS_MODULE=cluster_settings ./"${venv_dir}"/bin/django-admin flush
      DJANGO_SETTINGS_MODULE=cluster_settings ./"${venv_dir}"/bin/django-admin setup

    fi
    if [ "$take_a_snapshot" = true ]; then
      take_snapshot
    fi

    # Should we run in async mode with load balancing?
  if [ "${use_async}" = "1" ] || [ "${use_async}" -gt "0" ]; then
    echo "Running django server with uWSGI + HAProxy load balancing"
    echo "  Workers: ${num_server_workers}"
    echo "  Interpreter: ${interpreter}"
    echo "  Worker transport: ${worker_transport}"
    echo "  Base port: ${base_port}"
    echo "  Stats port: ${stats_port}"
    echo "  Load balancer: http://127.0.0.1:8000"
    echo "  HAProxy stats: http://127.0.0.1:${stats_port}/stats"

    # Check port availability before starting
    if ! check_port_range_available "${base_port}" "${num_server_workers}" "${stats_port}" "${worker_transport}"; then
      echo "ERROR: Cannot start server due to port conflicts"
      exit 1
    fi

    # Run the load balanced server with uWSGI + Proxygen + HAProxy
    DJANGO_SETTINGS_MODULE=cluster_settings \
    NUMA_PIN_WORKERS="${NUMA_PIN_WORKERS:-1}" \
      python start_loadbalanced_server.py \
        --use-uwsgi \
        --workers "${num_server_workers}" \
        --stats-port "${stats_port}" \
        --base-port "${base_port}" \
        --worker-transport "${worker_transport}" \
        --log-dir load_balancer_logs \
        > lb.log 2>&1
  else
    echo "Running django server with ${num_server_workers} uWSGI workers using ${interpreter} interpreter"

    "${venv_dir}"/bin/uwsgi \
      --ini uwsgi.ini \
      -H "${SCRIPT_ROOT}/../django-workload/django-workload/${venv_dir}" \
      --safe-pidfile "${SCRIPT_ROOT}/../uwsgi.pid" \
      --workers "${num_server_workers}"
  fi
}

start_client() {
  local num_client_workers=$1
  local duration=$2
  local siege_logs_path=$3
  local urls_path=$4
  local server_addr=$5
  local iterations="$6"
  local reps="$7"
  local server_pid="${8:-}"
  local warmup_duration="${9:-}"

  # Replace the host in url template to the actual server addr
  CLIENTS_DIR="${SCRIPT_ROOT}/../django-workload/client"
  URLS_TEMPLATE="${CLIENTS_DIR}/urls_template.txt"
  sed -e "s/\/\/.*:8000/\/\/${server_addr}:8000/g" \
      < "${URLS_TEMPLATE}" > "${URLS_TEMPLATE}.tmp"
  mv -f "${URLS_TEMPLATE}.tmp" "${URLS_TEMPLATE}"

  # Always use venv_cpython here because the interpreter type does not matter for the client
  # We're just making sure numpy exists for the run-siege script
  # shellcheck disable=SC1090,SC1091
  source "${SCRIPT_ROOT}/../django-workload/django-workload/venv_cpython/bin/activate"
  python_libs="${CPYTHON_PATH}/lib"
  export LD_LIBRARY_PATH="${python_libs}:${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"

  # Wait for the load balancer and Django workers to accept HTTP traffic.
  # Use the cheap index endpoint here; workload endpoints can spend their
  # first request doing CPU-heavy interpreter/JIT warmup on slower hosts.
  local readiness_timeout=120
  local readiness_start
  readiness_start=$(date +%s)
  echo "Waiting for server to accept HTTP traffic at http://localhost:8000..."
  while ! curl -s -f --max-time 2 http://localhost:8000/ > /dev/null 2>&1; do
    if [[ "$(($(date +%s) - readiness_start))" -ge "$readiness_timeout" ]]; then
      echo "Server did not become ready within ${readiness_timeout} seconds"
      exit 1
    fi
    sleep 1
  done
  echo "Server is accepting HTTP traffic!"

  # Wait for HAProxy to mark all backend workers as healthy
  # HAProxy health checks run every 2s and need 2 successful checks (rise 2)
  # So we need at least 4-6 seconds after initial connection for all workers
  # to be marked as UP. We wait for HAProxy stats to confirm all backends are UP.
  echo "Waiting for HAProxy to mark all backend workers as healthy..."
  local haproxy_retries=30
  while true; do
    # Query HAProxy stats and check if any backend is DOWN or not ready
    # HAProxy stats CSV format: backend name,server name,status,...
    local stats_output
    stats_output=$(curl -s "http://localhost:${stats_port}/stats;csv" 2>/dev/null || echo "")

    if [ -n "$stats_output" ]; then
      # Count workers that are UP vs total workers in django_workers backend
      # Use awk to avoid grep exit code issues (grep -c returns exit 1 when count is 0)
      local total_workers down_workers
      total_workers=$(echo "$stats_output" | awk '/django_workers,worker/{count++} END{print count+0}')
      down_workers=$(echo "$stats_output" | awk '/django_workers,worker/ && !/,UP,/{count++} END{print count+0}')

      if [ "$total_workers" -gt 0 ] && [ "$down_workers" -eq 0 ]; then
        echo "All $total_workers HAProxy backend workers are UP and healthy!"
        break
      else
        echo "Waiting for backend workers... ($((total_workers - down_workers))/$total_workers UP)"
      fi
    fi

    sleep 1
    haproxy_retries=$((haproxy_retries-1))
    if [[ "$haproxy_retries" -le 0 ]]; then
      echo "WARNING: Not all HAProxy backends became healthy within 30 seconds, proceeding anyway"
      break
    fi
  done

  # Allow the healthy workers to settle before optional workload warmup.
  echo "Brief delay before starting workload..."
  sleep 2

  if [ -n "$warmup_duration" ]; then
    local warmup_log="${BENCHPRESS_ROOT}/benchmarks/django_workload/warmup.log"
    echo "Running workload warmup for ${warmup_duration}..."
    if ! DCPERF_PERF_RECORD=0 run_benchmark \
      "${num_client_workers}" \
      "${warmup_duration}" \
      "./warmup.log" \
      "${urls_path}" \
      1 \
      0 \
      > "${warmup_log}" 2>&1; then
      echo "Workload warmup failed; output follows:"
      cat "${warmup_log}"
      exit 1
    fi
    echo "Workload warmup complete. Full output is available in ${warmup_log}"
  fi

  local breakdown_file=""
  if [ -n "$server_pid" ]; then
    breakdown_file="${BREAKDOWN_FOLDER}/breakdown.csv"
  fi

  run_benchmark "${num_client_workers}" "${duration}" "${siege_logs_path}" \
    "${urls_path}" "${iterations}" "${reps}" "$breakdown_file"
}

start_clientserver() {
  local cassandra_addr=$1
  local num_server_workers=$2
  local num_client_workers=$3
  local duration=$4
  local siege_logs_path=$5
  local urls_path=$6
  local iterations="$7"
  local reps="$8"
  local interpreter="${9:-cpython}"
  local use_async="${10:-0}"
  local use_jit="${11:-0}"
  local worker_transport="${12:-unix}"
  local warmup_duration="${13:-}"

  # create_breakdown_csv keeps an existing file, so start from a clean one.
  rm -f "${BREAKDOWN_FOLDER}/breakdown.csv"
  create_breakdown_csv "$BREAKDOWN_FOLDER"
  log_preprocessing_start "$BREAKDOWN_FOLDER" "$$"

  start_django_server "${cassandra_addr}" "${num_server_workers}" "${interpreter}" "${use_async}" "${use_jit}" "${worker_transport}" &
  server_pid="$!"

  # Wait for the server to start
  local retries_init=1200
  local retries=$retries_init
  while ! nc -z localhost 8000; do
      sleep 1
      retries=$((retries-1))
      echo "Waiting for Django server to start on port 8000, ${retries} retries left..."
      if [[ "$retries" -le 0 ]]; then
          echo "ERROR: Django server could not start within ${retries_init}s"
          cleanup
          return 1
      fi
      # fail early if the server process does not exist
      if ! kill -0 "$server_pid" 2>/dev/null; then
          echo "ERROR: Django server exited unexpectedly, stopping execution"
          echo "Please check logs to debug the problems"
          cleanup
          return 1
      fi
  done
  echo "Django server started on port 8000, will start client"

  local django_server_pid
  django_server_pid="$server_pid"

  log_preprocessing_end "$BREAKDOWN_FOLDER" "$$"

  start_client "${num_client_workers}" "${duration}" "${siege_logs_path}" \
    "${urls_path}" "127.0.0.1" "${iterations}" "${reps}" \
    "${django_server_pid}" "${warmup_duration}"

  log_postprocessing_start "$BREAKDOWN_FOLDER" "$$"

  # Report interpreter type
  echo "Interpreter: ${interpreter}"

  log_postprocessing_end "$BREAKDOWN_FOLDER" "$$"

  # Copy breakdown.csv directly to the metrics directory to avoid race
  # conditions when multiple runs share the same benchmarks/ directory.
  # BENCHPRESS_METRICS_DIR is set by benchpress before launching run.sh.
  if [ -n "${BENCHPRESS_METRICS_DIR:-}" ]; then
    local breakdown_src="${BREAKDOWN_FOLDER}/breakdown.csv"
    if [ -f "$breakdown_src" ]; then
      mkdir -p "$BENCHPRESS_METRICS_DIR"
      cp "$breakdown_src" "$BENCHPRESS_METRICS_DIR/"
      echo "Copied breakdown.csv to ${BENCHPRESS_METRICS_DIR}/"
    fi
  fi
}

main() {
  local num_server_workers
  num_server_workers="0"

  local num_client_workers
  num_client_workers="0"

  local num_cassandra_writes
  num_cassandra_writes="128"

  local iterations
  iterations="7"

  local reps
  reps="0"

  local duration
  duration='2M'

  local siege_logs_path
  siege_logs_path='./siege.log'

  local urls_path
  urls_path='urls.txt'

  local role
  role='clientserver'

  local cassandra_addr
  cassandra_addr='::1'

  local cassandra_addr
  cassandra_addr_IPV6=''

  local server_addr
  server_addr='127.0.0.1'

  local cassandra_bind_addr
  cassandra_bind_addr=''

  local take_a_snapshot
  take_a_snapshot=false

  local load_a_snapshot
  load_a_snapshot=false

  local skip_data_setup
  skip_data_setup=false

  local interpreter
  interpreter="cpython"

  local snapshot_dir
  snapshot_dir="${BENCHPRESS_ROOT}/benchmarks/django_workload/cassandra_snapshots/synthetic_dataset_snapshot"

  local use_async
  use_async=1

  local base_port
  base_port=16668

  local stats_port
  stats_port=8001

  local thrift_server_workers
  thrift_server_workers=0

  local cassandra_heap
  cassandra_heap=

  local use_jit
  use_jit=0

  local worker_transport
  worker_transport=unix

  local skip_datagen
  skip_datagen=0

  local warmup_duration
  warmup_duration=

  # Parse long options manually
  local args=()
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --interpreter)
        interpreter="$2"
        shift 2
        ;;
      --interpreter=*)
        interpreter="${1#*=}"
        shift
        ;;
      --use-async)
        use_async="$2"
        shift 2
        ;;
      --use-async=*)
        use_async="${1#*=}"
        shift
        ;;
      --base-port)
        base_port="$2"
        shift 2
        ;;
      --base-port=*)
        base_port="${1#*=}"
        shift
        ;;
      --cassandra-heap)
        cassandra_heap="$2"
        shift 2
        ;;
      --cassandra-heap=*)
        cassandra_heap="${1#*=}"
        shift
        ;;
      --thrift-server-workers)
        thrift_server_workers="$2"
        shift 2
        ;;
      --thrift-server-workers=*)
        thrift_server_workers="${1#*=}"
        shift
        ;;
      --use-jit)
        use_jit="$2"
        shift 2
        ;;
      --use-jit=*)
        use_jit="${1#*=}"
        shift
        ;;
      --skip-datagen)
        skip_datagen="$2"
        shift 2
        ;;
      --skip-datagen=*)
        skip_datagen="${1#*=}"
        shift
        ;;
      --warmup-duration)
        warmup_duration="$2"
        shift 2
        ;;
      --warmup-duration=*)
        warmup_duration="${1#*=}"
        shift
        ;;
      --worker-transport)
        worker_transport="$2"
        shift 2
        ;;
      --worker-transport=*)
        worker_transport="${1#*=}"
        shift
        ;;
      --)
        shift
        args+=("$@")
        break
        ;;
      *)
        args+=("$1")
        shift
        ;;
    esac
  done

  # Reset positional parameters to remaining args for getopts
  set -- "${args[@]}"

  while getopts 'w:x:y:i:p:d:l:s:r:c:z:b:L:t:ST:h' OPTION "${@}"; do
    case "$OPTION" in
      w)
        num_server_workers="${OPTARG}"
        ;;
      x)
        num_client_workers="${OPTARG}"
        ;;
      y)
        num_cassandra_writes="${OPTARG}"
        ;;
      i)
        iterations="${OPTARG}"
        ;;
      p)
        reps="${OPTARG}"
        ;;
      d)
        duration="${OPTARG}"
        ;;
      l)
        siege_logs_path="${OPTARG}"
        if [[ "$siege_logs_path" != './siege.log' ]]; then
          siege_logs_path="$(readlink -f "$siege_logs_path")"
        fi
        ;;
      s)
        urls_path="${OPTARG}"
        if [[ "$urls_path" != 'urls.txt' ]]; then
          urls_path="$(readlink -f "$urls_path")"
        fi
        ;;
      r)
        role="${OPTARG}"
        ;;
      c)
        cassandra_addr="${OPTARG}"
        ;;
      z)
        server_addr="${OPTARG}"
        ;;
      b)
        cassandra_bind_addr="${OPTARG}"
        ;;
      t)
        take_a_snapshot=true
        snapshot_dir="${OPTARG}"
        # Check if snapshot_dir is a relative path and prepend BENCHPRESS_ROOT if it is
        if [[ ! "${snapshot_dir}" = /* ]]; then
          snapshot_dir="${BENCHPRESS_ROOT}/${snapshot_dir}"
        fi
        ;;

      L)
        load_a_snapshot=true
        skip_data_setup=true
        snapshot_dir="${OPTARG}"
        # Check if snapshot_dir is a relative path and prepend BENCHPRESS_ROOT if it is
        if [[ ! "${snapshot_dir}" = /* ]]; then
          snapshot_dir="${BENCHPRESS_ROOT}/${snapshot_dir}"
        fi
        # Check if snapshot_dir exists
        if [ ! -d "$snapshot_dir" ]; then
          echo "Error: Snapshot directory $snapshot_dir does not exist"
          exit 1
        fi
        ;;
      S)
        skip_data_setup=true
        ;;
      T)
        stats_port="${OPTARG}"
        ;;
      h)
        show_help
        exit 0
        ;;
      ?)
        show_help >&2
        exit 1
        ;;
    esac
  done
  shift "$((OPTIND - 1))"

  local auto_workers
  auto_workers="$(default_worker_count)" || {
    echo "Cannot determine MemAvailable for automatic worker sizing" >&2
    exit 1
  }
  if [ "$num_server_workers" -eq 0 ]; then
    num_server_workers="$auto_workers"
  fi
  if [ "$num_client_workers" -le 0 ]; then
    num_client_workers="$auto_workers"
  fi
  if [ "$thrift_server_workers" -le 0 ]; then
    thrift_server_workers="$auto_workers"
  fi

  if [ "${worker_transport}" != "unix" ] && [ "${worker_transport}" != "tcp" ]; then
    echo "Invalid --worker-transport '${worker_transport}', expected 'unix' or 'tcp'"
    exit 1
  fi

  # Check if $cassandra_addr is in IPv4 format, if so convert to IPv6 format
  if [[ $cassandra_addr =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    # IPv4 format detected, convert to IPv6 format
    cassandra_addr_IPV6="::FFFF:$cassandra_addr"
  else
    # Not IPv4 format, just copy the value
    cassandra_addr_IPV6="$cassandra_addr"
  fi

  readonly num_server_workers
  readonly num_client_workers
  readonly num_cassandra_writes
  readonly iterations
  readonly reps
  readonly duration
  readonly siege_logs_path
  readonly urls_path
  readonly role
  readonly cassandra_addr
  readonly server_addr
  readonly cassandra_bind_addr
  readonly take_a_snapshot
  readonly load_a_snapshot
  readonly use_async
  readonly use_jit
  readonly worker_transport
  readonly skip_datagen
  readonly warmup_duration

  # Export skip_datagen as environment variable for use in start_django_server
  export SKIP_DATAGEN="${skip_datagen}"


  # overwrite the cassandra heap size
  if [ -n "$cassandra_heap" ]; then
    if ! [[ "$cassandra_heap" =~ ^[0-9]+[GgMm]?$ ]]; then
      echo "Invalid cassandra_heap: '$cassandra_heap' (expected e.g. 1536M or 2G)" >&2
      exit 1
    fi
    _heap_n="${cassandra_heap%[GgMm]}"
    case "${cassandra_heap#"$_heap_n"}" in
      G|g) _heap_mb=$(( _heap_n * 1024 )) ;;
      *)   _heap_mb="$_heap_n" ;;
    esac
    export JVM_EXTRA_OPTS="-Xms$(( _heap_mb / 2 ))M -Xmx${_heap_mb}M -Xmn$(( _heap_mb / 4 ))M"
    echo "Cassandra heap override: ${JVM_EXTRA_OPTS}"
  fi

  if [ "$role" = "db" ]; then
    start_thrift_servers "$thrift_server_workers"
    start_cassandra "$num_cassandra_writes" "$cassandra_bind_addr";
  elif [ "$role" = "clientserver" ]; then
    start_clientserver "$cassandra_addr" "$num_server_workers" "$num_client_workers" \
      "$duration" "$siege_logs_path" "$urls_path" "$iterations" "$reps" \
      "${interpreter}" "${use_async}" "${use_jit}" "${worker_transport}" \
      "${warmup_duration}";
  elif [ "$role" = "client" ]; then
    start_client "$num_client_workers" "$duration" "$siege_logs_path" \
      "$urls_path" "$server_addr" "$iterations" "$reps" "" \
      "${warmup_duration}";
  elif [ "$role" = "server" ]; then
    start_django_server "$cassandra_addr" "$num_server_workers" "$interpreter" "${use_async}" "${use_jit}" "${worker_transport}";
    # Report interpreter type
    echo "Interpreter: ${interpreter}"
  elif [ "$role" = "standalone" ]; then
    start_thrift_servers "$thrift_server_workers"
    start_cassandra "$num_cassandra_writes" 127.0.0.1 &
    start_clientserver "$cassandra_addr" "$num_server_workers" "$num_client_workers" \
      "$duration" "$siege_logs_path" "$urls_path" "$iterations" "$reps" "$interpreter" \
      "${use_async}" "${use_jit}" "${worker_transport}" "${warmup_duration}";

  else
    echo "Role $role is invalid, it can only be 'db' or 'clientserver' or 'standalone'";
    exit 1
  fi
  exit 0
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi
