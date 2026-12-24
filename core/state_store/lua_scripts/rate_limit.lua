-- Sliding-window rate limiter (atomic, single EVALSHA round-trip).
--
-- KEYS[1] = ratelimit zset key            ("mcp-gw:ratelimit:{key}")
-- ARGV[1] = now        (unix timestamp, float — supplied by the client so that
--                       the window is immune to pod clock drift between ZADDs)
-- ARGV[2] = window     (seconds)
-- ARGV[3] = limit      (max hits per window)
-- ARGV[4] = member     (unique request id; score == timestamp)
--
-- Returns {count_in_window, allowed} where allowed is 1|0.
local key    = KEYS[1]
local now    = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local limit  = tonumber(ARGV[3])
local member = ARGV[4]

-- drop hits that slid out of the window
redis.call("ZREMRANGEBYSCORE", key, "-inf", now - window)
-- record this hit (the rejected request also occupies a slot — same semantics
-- as the in-memory sliding-window implementation, see core/state_store/memory.py)
redis.call("ZADD", key, now, member)
local count = redis.call("ZCARD", key)
-- keep idle keys from leaking: expire shortly after the window closes
redis.call("EXPIRE", key, math.ceil(window) + 1)

if count <= limit then
    return {count, 1}
end
return {count, 0}
