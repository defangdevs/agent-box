## Containers: rootless docker, one daemon per user

`docker compose up` works here once docker is in your own profile (about
970 MiB, so it is not preinstalled):

    nix profile add nixpkgs#docker      # docker, dockerd-rootless, compose v2
    @DOCKER_RESTART_CMD@
    docker compose up

The daemon is a supervised unit, one per user: it survives your session and
reboots, `DOCKER_HOST` is already set, and you may restart or stop only your
OWN daemon. Restart it after you first install docker. Images live under
`~/.local/share/docker` and are big: check `df -h /` before a large pull and
run `docker system prune` when you finish. Containers do not separate one
session from another; only a separate Linux user does. To deploy a compose
file instead of running it, `defang compose up` needs no local daemon.
