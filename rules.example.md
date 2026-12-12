House rules for my-server (used by the prompts new_service / update_service and the resource host://rules):
- Stack: /opt/stacks/<service>/docker-compose.yml + .env; data under /srv/<service> (bind mounts).
- Containers: restart: unless-stopped, security_opt no-new-privileges:true; read_only and cap_drop where possible.
- Network: the shared Traefik network `traefik`; label traefik.docker.network=traefik when a service has more networks.
- Traefik: router rule Host(`<service>.example.com`), entrypoint websecure, tls.certresolver letsencrypt;
  unique router and middleware names (never redefine a shared name like `default`).
- Login: middleware `auth@file` for everything that is not public.
- Never mount the Docker socket directly, only through a socket proxy.
- Before every change a copy <file>.bak-<date>[-reason].
- Test containers NEVER get Traefik labels; remove them right after the test.
- New data paths go into the backup configuration (/etc/backup/paths.conf).
- Start and update stacks with stack_up, undo with stack_rollback.
