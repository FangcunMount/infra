set -euo pipefail
umask 077
test "$RUNNER_ENVIRONMENT" = github-hosted
test "$RUNNER_OS:$RUNNER_ARCH" = Linux:X64
test "$GITHUB_REF" = refs/heads/codex/f07-a04-overlayfs-20261130
[[ "$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT" =~ ^[0-9]+-[0-9]+$ ]]
test -z "${DOCKER_HOST:-}${DOCKER_CONTEXT:-}"

fixture_dir=$(cd "$(dirname "$0")" && pwd)
runtime=$(mktemp -d)
daemon="f07-a04-daemon-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"
tool_image="f07-a04-runtime:$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"
host_payload="f07-a04-python:$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"
inner_payload=f07-a04-fixture:python
python_image=docker.io/library/python@sha256:a61cbd76a882645de7f91423329fe43a67eed60d7da24f9e5331414bb3618b20
label=org.fangcunmount.f07.a04.daemon
if docker container inspect "$daemon" >/dev/null 2>&1; then
    exit 1
fi
cid=
cleanup() {
    if test -n "$cid"; then
        test "$(docker inspect --format '{{index .Config.Labels "org.fangcunmount.f07.a04.daemon"}}' "$cid")" = "$daemon"
        docker rm -f -v "$cid" >/dev/null
        cid=
    fi
    docker image rm "$host_payload" "$tool_image" >/dev/null 2>&1 || true
    rm -f "$runtime/identity.json" "$runtime/Dockerfile"
    rmdir "$runtime"
}
trap cleanup EXIT

cat > "$runtime/Dockerfile" <<'DOCKERFILE'
FROM docker.io/library/docker@sha256:df0a33cee340ca6bf54b991776aa7b0adecd2f11f426e91a855205c4dede6687
RUN apk add --no-cache python3 openssl util-linux-misc \
    && test -x /usr/bin/nsenter \
    && (test -x /usr/bin/docker || ln -s "$(command -v docker)" /usr/bin/docker)
DOCKERFILE
docker build --platform linux/amd64 -q -t "$tool_image" "$runtime" >&2
docker pull --platform linux/amd64 --quiet "$python_image" >&2
docker tag "$python_image" "$host_payload"
docker image inspect --format '{{json .RootFS.Layers}}' "$host_payload" > "$runtime/identity.json"
cid=$(docker run -d --name "$daemon" --label "$label=$daemon" --privileged --network none \
    --memory 2g --cpus 2 --entrypoint dockerd "$tool_image" --host unix:///var/run/docker.sock \
    --feature containerd-snapshotter=true)
docker inspect "$cid" | jq -e '.[0] | .HostConfig.NetworkMode=="none" and
    ([.Mounts[] | select(.Type=="bind")] | length)==0 and .HostConfig.PublishAllPorts==false' >/dev/null
for attempt in $(seq 1 40); do
    if docker exec "$cid" /usr/bin/docker version --format '{{.Server.Version}}' > /dev/null 2>&1; then
        break
    fi
    sleep .25
done
test "$(docker exec "$cid" /usr/bin/docker version --format '{{.Server.Version}}')" = 29.4.1
docker image save "$host_payload" | docker exec -i "$cid" /usr/bin/docker image load >&2
docker exec "$cid" /usr/bin/docker tag "$host_payload" "$inner_payload"
test "$(docker exec "$cid" /usr/bin/docker image inspect --format '{{json .RootFS.Layers}}' "$inner_payload")" = "$(cat "$runtime/identity.json")"
docker cp "$fixture_dir" "$cid:/tmp/a04"
docker exec -e RUNNER_ENVIRONMENT -e RUNNER_OS -e RUNNER_ARCH -e GITHUB_REF -e GITHUB_RUN_ID \
    -e GITHUB_RUN_ATTEMPT -e GITHUB_SHA "$cid" /usr/bin/python3 -B /tmp/a04/fixture.py
cleanup
trap - EXIT
test -z "$(docker ps -aq --filter "label=$label=$daemon")"
printf '%s\n' 'owned_daemon_removed=true' >&2
