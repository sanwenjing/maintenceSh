#!/bin/sh

[ -n "$INCLUDE_ONLY" ] || {
	. /lib/functions.sh
	. ../netifd-proto.sh
	init_proto "$@"
}

append_args() {
	while [ $# -gt 0 ]; do
		append cmdline "'${1//\'/\'\\\'\'}'"
		shift
	done
}

proto_openconnect_init_config() {
	proto_config_add_string "server"
	proto_config_add_string "uri"
	proto_config_add_int "port"
	proto_config_add_int "mtu"
	proto_config_add_int "juniper"
	proto_config_add_int "reconnect_timeout"
	proto_config_add_string "vpn_protocol"
	proto_config_add_boolean "no_dtls"
	proto_config_add_string "interface"
	proto_config_add_string "username"
	proto_config_add_string "serverhash"
	proto_config_add_string "authgroup"
	proto_config_add_string "usergroup"
	proto_config_add_string "password"
	proto_config_add_string "password2"
	proto_config_add_string "token_mode"
	proto_config_add_string "token_secret"
	proto_config_add_string "token_script"
	proto_config_add_string "os"
	proto_config_add_string "csd_wrapper"
	proto_config_add_string "proxy"
	proto_config_add_array 'form_entry:regex("[^:]+:[^=]+=.*")'
	no_device=1
	available=1
}

proto_openconnect_add_form_entry() {
	[ -n "$1" ] && append_args --form-entry "$1"
}

proto_openconnect_refresh_pin() {
	local pc="$1" url="$2" hostport host port raw fp try
	[ -n "$url" ] || return 0
	case "$url" in
		*://*) ;;
		*) return 0 ;;
	esac
	url="${url#*://}"
	url="${url%%[/?#]*}"
	hostport="$url"
	[ -n "$hostport" ] || return 0
	command -v openssl >/dev/null 2>&1 || return 0
	case "$hostport" in
		*:*:*)
			return 0
			;;
		*:*)
			host="${hostport%:*}"
			port="${hostport##*:}"
			;;
		*)
			host="$hostport"
			port="443"
			;;
	esac
	[ -n "$host" ] || return 0
	[ -n "$port" ] || port="443"

	raw=""
	try=1
	while [ "$try" -le 3 ]; do
		if command -v timeout >/dev/null 2>&1; then
			raw=$(timeout 10 openssl s_client -connect "$host:$port" -servername "$host" </dev/null 2>/dev/null)
		else
			raw=$(openssl s_client -connect "$host:$port" -servername "$host" </dev/null 2>/dev/null)
		fi
		case "$raw" in
			*"BEGIN CERTIFICATE"*) break ;;
		esac
		raw=""
		try=$((try + 1))
		[ "$try" -le 3 ] && sleep 1
	done

	case "$raw" in
		*"BEGIN CERTIFICATE"*) ;;
		*)
			logger -t openconnect "cannot fetch server cert from $host:$port, keep existing pin"
			return 0
			;;
	esac

	fp=$(printf '%s\n' "$raw" | openssl x509 -pubkey -noout 2>/dev/null \
		| openssl pkey -pubin -outform DER 2>/dev/null \
		| openssl dgst -sha256 -binary 2>/dev/null \
		| openssl base64 -A 2>/dev/null \
		| tr -d '\n')
	[ ${#fp} -eq 44 ] || {
		logger -t openconnect "bad fingerprint from $host:$port, keep existing pin"
		return 0
	}
	fp="pin-sha256:$fp"
	if [ "$fp" != "$serverhash" ]; then
		logger -t openconnect "cert pin update for $host:$port: '${serverhash:-none}' -> '$fp'"
		[ -n "$pc" ] && {
			uci -q set "network.$pc.serverhash=$fp"
			uci -q commit network
		}
		serverhash="$fp"
	else
		logger -t openconnect "cert pin verified for $host:$port"
	fi
	return 0
}

proto_openconnect_setup() {
	local config="$1"

	json_get_vars \
		authgroup \
		csd_wrapper \
		form_entry \
		interface \
		juniper \
		vpn_protocol \
		mtu \
		no_dtls \
		os \
		password \
		password2 \
		port \
		proxy \
		reconnect_timeout \
		server \
		uri \
		serverhash \
		token_mode \
		token_script \
		token_secret \
		usergroup \
		username \

	ifname="vpn-$config"

	logger -t openconnect "initializing..."

	[ -n "$interface" ] && {
		logger -t "openconnect" "adding host dependency for $server at $config"
		for ip in $(resolveip -t 10 "$server"); do
			logger -t "openconnect" "adding host dependency for $ip at $config"
			proto_add_host_dependency "$config" "$ip" "$interface"
		done
	}

	[ -n "$port" ] && port=":$port"

	[ -z "$server" ] && [ -n "$uri" ] && server="$uri"
	append_args "$server$port" -i "$ifname" --non-inter --syslog --script /lib/netifd/vpnc-script
	[ "$no_dtls" = 1 ] && append_args --no-dtls
	[ -n "$mtu" ] && append_args --mtu "$mtu"

	# migrate to standard config files
	[ -f "/etc/config/openconnect-user-cert-vpn-$config.pem" ] && mv "/etc/config/openconnect-user-cert-vpn-$config.pem" "/etc/openconnect/user-cert-vpn-$config.pem"
	[ -f "/etc/config/openconnect-user-key-vpn-$config.pem" ] && mv "/etc/config/openconnect-user-key-vpn-$config.pem" "/etc/openconnect/user-key-vpn-$config.pem"
	[ -f "/etc/config/openconnect-ca-vpn-$config.pem" ] && mv "/etc/config/openconnect-ca-vpn-$config.pem" "/etc/openconnect/ca-vpn-$config.pem"

	[ -f /etc/openconnect/user-cert-vpn-$config.pem ] && append_args -c "/etc/openconnect/user-cert-vpn-$config.pem"
	[ -f /etc/openconnect/user-key-vpn-$config.pem ] && append_args --sslkey "/etc/openconnect/user-key-vpn-$config.pem"
	[ -f /etc/openconnect/ca-vpn-$config.pem ] && {
		append_args --cafile "/etc/openconnect/ca-vpn-$config.pem"
		append_args --no-system-trust
	}

	[ "${juniper:-0}" -gt 0 ] && [ -z "$vpn_protocol" ] && {
		vpn_protocol="nc"
	}

	[ -n "$vpn_protocol" ] && {
		append_args --protocol "$vpn_protocol"
	}

	# 可用性优先：证书换了就跟着更新指纹（有 cafile 时不介入）
	[ -f "/etc/openconnect/ca-vpn-$config.pem" ] || proto_openconnect_refresh_pin "$config" "$server"

	[ -n "$serverhash" ] && {
		append_args "--servercert=$serverhash"
		append_args --no-system-trust
	}
	[ -n "$authgroup" ] && append_args --authgroup "$authgroup"
	[ -n "$usergroup" ] && append_args --usergroup "$usergroup"
	[ -n "$username" ] && append_args -u "$username"
	[ -n "$password" ] || [ "$token_mode" = "script" ] && {
		umask 077
		mkdir -p /var/etc
		pwfile="/var/etc/openconnect-$config.passwd"
		[ -n "$password" ] && {
			echo "$password" > "$pwfile"
			[ -n "$password2" ] && echo "$password2" >> "$pwfile"
		}
		[ "$token_mode" = "script" ] && {
			$token_script >> "$pwfile" 2> /dev/null || {
				logger -t openconenct "Cannot get password from script '$token_script'"
				proto_setup_failed "$config"
			}
		}
		append_args --passwd-on-stdin
	}

	[ -n "$token_mode" -a "$token_mode" != "script" ] && append_args "--token-mode=$token_mode"
	[ -n "$token_secret" ] && append_args "--token-secret=$token_secret"
	[ -n "$os" ] && append_args "--os=$os"
	[ -n "$csd_wrapper" ] && [ -x "$csd_wrapper" ] && append_args "--csd-wrapper=$csd_wrapper"
	[ -n "$proxy" ] && append_args "--proxy=$proxy"
	[ -n "$reconnect_timeout" ] && append_args "--reconnect-timeout=$reconnect_timeout"

	json_for_each_item proto_openconnect_add_form_entry form_entry

	proto_export INTERFACE="$config"
	logger -t openconnect "executing 'openconnect $cmdline'"

	if [ -f "$pwfile" ]; then
		eval "proto_run_command '$config' /usr/sbin/openconnect-wrapper '$pwfile' $cmdline"
	else
		eval "proto_run_command '$config' /usr/sbin/openconnect $cmdline"
	fi
}

proto_openconnect_teardown() {
	local config="$1"

	pwfile="/var/etc/openconnect-$config.passwd"

	rm -f $pwfile
	logger -t openconnect "bringing down openconnect"
	proto_kill_command "$config" 2
}

[ -n "$INCLUDE_ONLY" ] || {
	add_protocol openconnect
}
