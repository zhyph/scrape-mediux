#!/bin/sh
# Entrypoint for the scrape-mediux container.
#
# When PUID and/or PGID are set, the application is run as that uid/gid instead
# of root, and the writable paths are chowned so the dropped user can use them.
# When neither is set the behaviour is unchanged: the application runs as root,
# exactly as it did before this entrypoint existed.
set -eu

APP_USER="mediux"
APP_GROUP="mediux"

# Paths the application needs to write to. Only those that actually exist are
# touched, so unmounted optional volumes are skipped.
WRITABLE_PATHS="/app /config /profile /out"

run_as_root() {
	exec "$@"
}

if [ -z "${PUID:-}" ] && [ -z "${PGID:-}" ]; then
	run_as_root "$@"
fi

puid="${PUID:-0}"
pgid="${PGID:-0}"

case "${puid}${pgid}" in
*[!0-9]*)
	echo "entrypoint: PUID/PGID must be numeric (got PUID=${puid} PGID=${pgid}), running as root" >&2
	run_as_root "$@"
	;;
esac

if [ "$puid" -eq 0 ] && [ "$pgid" -eq 0 ]; then
	run_as_root "$@"
fi

# Reuse an existing group/user with the requested id if one is already present,
# otherwise create one. /etc/group and /etc/passwd are read directly so this
# does not depend on getent being available.
group_name="$(awk -F: -v gid="$pgid" '$3 == gid { print $1; exit }' /etc/group)"
if [ -z "$group_name" ]; then
	addgroup -g "$pgid" "$APP_GROUP"
	group_name="$APP_GROUP"
fi

user_name="$(awk -F: -v uid="$puid" '$3 == uid { print $1; exit }' /etc/passwd)"
if [ -z "$user_name" ]; then
	adduser -D -u "$puid" -G "$group_name" "$APP_USER"
	user_name="$APP_USER"
fi

# Chromium writes crash dumps and scratch files under HOME. Leaving it as
# /root would make those writes fail once privileges are dropped.
user_home="$(awk -F: -v uid="$puid" '$3 == uid { print $6; exit }' /etc/passwd)"
if [ -n "$user_home" ]; then
	HOME="$user_home"
	export HOME
	mkdir -p "$HOME"
	chown "$puid:$pgid" "$HOME" 2>/dev/null || true
fi

for path in $WRITABLE_PATHS; do
	[ -d "$path" ] || continue
	# Bind-mounted host directories can be large or read-only; a failure here is
	# reported but is not fatal, the application will surface a clearer error.
	chown -R "$puid:$pgid" "$path" 2>/dev/null ||
		echo "entrypoint: could not chown $path to $puid:$pgid, continuing" >&2
done

echo "entrypoint: running as ${user_name}:${group_name} (${puid}:${pgid})"
exec su-exec "$puid:$pgid" "$@"
