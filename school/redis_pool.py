"""Process-wide Redis connection pools for the Django cache backends.

Django keeps cache backends in a contextvar-local container (``caches``),
so every Waitress thread builds its own ``RedisCacheClient`` — and with it
its own connection pool.  The server runs up to 64 threads, which meant 50+
idle sockets opened to Redis.  That trips the Windows Redis fork's ~64
socket service cliff: past it the server stops waking on most connections
and *every* cache call stalls ~40 ms waiting for its next poll tick
(measured: 1.6 ms -> 38 ms exactly at 63 idle connections).

Connection pools are designed to be shared across threads — redis-py
checks sockets out under a lock, and ``BlockingConnectionPool`` waits for
a free socket instead of raising — so this module keys the pools by their
configuration at module scope instead of letting each thread grow its own:

* ``default``            -> one pool, max 16 sockets
* ``csv_upload``         -> one pool, max 4 sockets (namespace ``csv_upload``)
* ``pdf_generation``     -> one pool, max 4 sockets (namespace ``pdf_generation``)

20 sockets in total no matter how many threads serve requests.
"""
import threading

from django.core.cache.backends.redis import RedisCache, RedisCacheClient
from django.utils.functional import cached_property

# (namespace, server_url, pool_class, pool_options) -> pool, shared by every
# thread in this process.  Built lazily; guarded so a race can't create two
# pools for one key.
_pools = {}
_pools_lock = threading.Lock()


class SharedPoolRedisCacheClient(RedisCacheClient):
    """RedisCacheClient whose pools live at module scope (see above)."""

    pool_namespace = ""

    def _get_connection_pool(self, write):
        index = self._get_connection_pool_index(write)
        # Options hold classes (parser_class) and ints — repr() keeps the
        # key hashable while distinguishing configurations; sorting compares
        # the unique option names first, so values are never ordered.
        options_key = tuple(
            sorted((k, repr(v)) for k, v in self._pool_options.items())
        )
        key = (self.pool_namespace, self._servers[index],
               self._pool_class, options_key)
        with _pools_lock:
            pool = _pools.get(key)
            if pool is None:
                pool = self._pool_class.from_url(
                    self._servers[index], **self._pool_options
                )
                _pools[key] = pool
            return pool


class SharedPoolRedisCache(RedisCache):
    """RedisCache that hands every thread the shared pools above."""

    def __init__(self, server, params):
        super().__init__(server, params)
        self._class = SharedPoolRedisCacheClient
        # Top-level settings key (ignored by the stock backend) naming this
        # alias so csv_upload and pdf_generation never share one pool.
        self._pool_namespace = params.get("POOL_NAMESPACE", "")

    @cached_property
    def _cache(self):
        client = self._class(self._servers, **self._options)
        client.pool_namespace = self._pool_namespace
        return client
