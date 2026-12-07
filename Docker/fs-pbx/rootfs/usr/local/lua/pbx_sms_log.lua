-- SIP 短信：记录到 v_pbx_sms（只记 text/plain 正文），再用 chat API 原样转发。
-- 由 mod_sms 的 chatplan（public / default）调用。
--
-- 事实依据（实测 serialize 出来的事件）：
--   type        = 内容类型（不是 content-type）
--   to_user/to_host、from_user/from_host、dest_proto、context 都是现成的
--   mod_sms 自带的 send 在这套环境里静默不投递，只有 chat API 真能发出去
local DBG = "/var/log/freeswitch/pbx-sms.log"
local function d(m)
  local f = io.open(DBG, "a+")
  if not f then return end
  local sz = f:seek("end")
  if sz and sz > 1048576 then          -- 超过 1MB 就重开
    f:close()
    f = io.open(DBG, "w")
    if not f then return end
  end
  f:write(os.date("%Y-%m-%d %H:%M:%S") .. " " .. tostring(m) .. "\n")
  f:close()
end

local function hdr(name)
  if not message then return nil end
  local ok, v = pcall(function() return message:getHeader(name) end)
  if ok and v and v ~= "" then return v end
  return nil
end

local ok, err = pcall(function()
  if not message then d("无 message 对象") return end

  local fuser = hdr("from_user") or ""
  local fhost = hdr("from_host") or "frp.example.com"
  local tuser = hdr("to_user") or ""
  local thost = hdr("to_host") or "frp.example.com"
  local ctype = (hdr("type") or ""):lower()
  local body = nil
  local bok, bv = pcall(function() return message:getBody() end)
  if bok then body = bv end

  local is_text = ctype:find("^text/plain") ~= nil
  d(string.format("from=%s@%s to=%s@%s type=%s bodylen=%s text=%s",
      fuser, fhost, tuser, thost, ctype, tostring(body and #body), tostring(is_text)))

  if fuser == "" or tuser == "" then d("缺主被叫，跳过") return end

  -- 送达/已读回执（message/imdn+xml、message/delivery-status）不是用户短信：只转发，不记录
  local is_receipt = ctype:find("imdn") ~= nil or ctype:find("report") ~= nil
                      or ctype:find("delivery%-status") ~= nil

  -- ---- 1) 记录 ----
  local store_body = (is_text and not is_receipt) and body or nil
  local dbok, dberr = pcall(function()
    if is_receipt then return end
    local db = freeswitch.Dbh("pgsql://host=127.0.0.1 dbname=fusionpbx user=fusionpbx password=fpbx_local_only")
    db:query([[CREATE TABLE IF NOT EXISTS v_pbx_sms (
        sms_uuid uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        domain_name text, direction text DEFAULT 'internal',
        from_number text, to_number text, content_type text, body text,
        body_bytes integer, recorded boolean DEFAULT false, call_uuid text,
        created_at timestamptz DEFAULT now())]])
    local function esc(s)
      if s == nil then return "NULL" end
      s = tostring(s):gsub("%z", "")
      return "'" .. s:gsub("'", "''") .. "'"
    end
    db:query(string.format(
      "INSERT INTO v_pbx_sms (domain_name,direction,from_number,to_number,content_type,body,body_bytes,recorded,call_uuid) VALUES ('%s','internal',%s,%s,%s,%s,%d,%s,%s)",
      thost:gsub("'", ""), esc(fuser), esc(tuser), esc(ctype),
      esc(store_body), (body and #body or 0), store_body and "true" or "false",
      esc(hdr("sip_call_id") or "")))
    db:release()
  end)
  d("入库 " .. (is_receipt and "跳过（回执）" or (dberr and ("失败：" .. tostring(dberr)) or (store_body and ("含正文 " .. tostring(#store_body)) or "仅元数据"))))

  -- ---- 2) 转发 ----
  -- chat API 用 | 分隔参数；正文里若有 | 会被截断，这是已知限制
  local api = freeswitch.API()
  local res = api:executeString(string.format("chat sip|%s@%s|%s@%s|%s|%s",
      fuser, fhost, tuser, thost, body or "", (ctype ~= "" and ctype or "text/plain")))
  d("转发 " .. tuser .. "@" .. thost .. " → " .. tostring(res))
end)

if not ok then d("异常：" .. tostring(err)) end
