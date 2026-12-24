-- Compare-and-delete lock release (simplified Redlock semantics).
--
-- A bare DEL would let pod A remove a lock that already expired server-side
-- and was re-acquired by pod B. The owner token written at acquire time is
-- compared here, so only the holder can release.
--
-- KEYS[1] = lock key   ("mcp-gw:lock:{name}")
-- ARGV[1] = owner token (unique value stored via SET NX EX at acquire)
--
-- Returns 1 when the lock was deleted, 0 on token mismatch / missing key.
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("DEL", KEYS[1])
end
return 0
