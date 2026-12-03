#!/bin/sh
# 把 blocklist 相关改动接进现有文件。幂等：跑多次不会重复插。
set -e

R=/root/git/maintenceSh/Docker/fs-pbx/rootfs
A=$R/var/www/pbxapi

# 1) routes.php：插在「token 自身」段之前
if ! grep -q '/api/v1/blocklist' "$A/routes.php"; then
  awk 'BEGIN{while((getline l < "/root/git/maintenceSh/Docker/fs-pbx/tools/routes_ins.txt")>0) ins=ins l "\n"} /token 自身/{printf "%s", ins} {print}' \
      "$A/routes.php" > "$A/routes.php.new"
  mv "$A/routes.php.new" "$A/routes.php"
  echo "routes.php: inserted"
else
  echo "routes.php: already patched"
fi

# 2) index.php：加载 handler
if ! grep -q 'handlers/blocklist.php' "$A/index.php"; then
  sed -i "s|require __DIR__ . '/handlers/security.php';|require __DIR__ . '/handlers/security.php';\nrequire __DIR__ . '/handlers/blocklist.php';|" "$A/index.php"
  echo "index.php: inserted"
else
  echo "index.php: already patched"
fi

# 3) help.php：能力位翻真
if grep -q "'blocklist'       => false" "$A/handlers/help.php"; then
  sed -i "s|'blocklist'       => false|'blocklist'       => true|" "$A/handlers/help.php"
  echo "help.php: blocklist -> true"
else
  echo "help.php: already true or pattern changed"
fi

# 4) crontab：每分钟清过期
C=$R/etc/crontabs/root
if [ -f "$C" ] && ! grep -q blocklist-gc "$C"; then
  printf '\n# 封禁名单：每分钟清一次过期项（mod_blacklist 不认 TTL）\n* * * * * php /var/www/pbxapi/bin/blocklist-gc.php >/dev/null 2>&1\n' >> "$C"
  echo "crontab: appended"
else
  echo "crontab: already patched or missing"
fi

echo "--- verify ---"
grep -c "blocklist" "$A/routes.php" || true
grep -n "blocklist" "$A/handlers/help.php" | head -2
grep -n "blocklist-gc" "$C" || true
