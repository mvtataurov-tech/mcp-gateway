-- Heartbeat renewal for a held lock (leader election).
--
-- The leader extends the TTL every ttl/3 seconds. Ownership is verified
-- against the token written at acquire time, so a lock that already expired
-- server-side and was re-acquired by another pod does NOT renew — the old
-- leader learns it lost leadership (return 0) instead of silently extending
-- a foreign lock.
--
-- KEYS[1] = lock key    ("mcp-gw:lock:{name}")
-- ARGV[1] = owner token (unique value stored via SET NX EX at acquire)
-- ARGV[2] = new TTL in seconds
--
-- Returns 1 when renewed, 0 on token mismatch / missing key.
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("EXPIRE", KEYS[1], tonumber(ARGV[2]))
end
return 0
