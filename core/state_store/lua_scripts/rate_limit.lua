-- Sliding-window rate limiter (atomic, single EVALSHA round-trip).
--
-- KEYS[1] = ratelimit zset key            ("mcp-gw:ratelimit:{key}")
-- ARGV[1] = window     (seconds)
-- ARGV[2] = limit      (max hits per window)
-- ARGV[3] = member     (unique request id)
--
-- The clock is Redis TIME, so pod clock drift cannot skew the window.
-- Rejected requests are not recorded: a client that keeps hammering recovers
-- as soon as its accepted hits leave the window (same as the memory store).
--
-- Returns {count_in_window, allowed} where allowed is 1|0.
local key    = KEYS[1]
local window = tonumber(ARGV[1])
local limit  = tonumber(ARGV[2])
local member = ARGV[3]

local time = redis.call("TIME")
local now = tonumber(time[1]) + tonumber(time[2]) / 1000000

-- drop hits that slid out of the window
redis.call("ZREMRANGEBYSCORE", key, "-inf", string.format("%.6f", now - window))
local count = redis.call("ZCARD", key)
if count >= limit then
    return {count, 0}
end
redis.call("ZADD", key, string.format("%.6f", now), member)
-- keep idle keys from leaking: expire shortly after the window closes
redis.call("EXPIRE", key, math.ceil(window) + 1)
return {count + 1, 1}
