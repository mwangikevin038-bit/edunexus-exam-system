"""Dev-only middleware to disable browser caching on page responses.

Static and media assets are exempt: WhiteNoise (and Django's static serve
view) send ETag/Last-Modified and honour conditional requests, so an
unchanged asset is served from the browser cache or costs a ~0 ms 304
instead of a full re-download on every navigation. Forcing no-store on
them made the browser refetch every CSS/JS/image each time.
"""


class NoCacheMiddleware:
    _UNCACHED_PREFIXES = ('/static/', '/media/')

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path.startswith(self._UNCACHED_PREFIXES):
            return self.get_response(request)
        response = self.get_response(request)
        response['Cache-Control'] = 'no-cache, no-store, must-revalidate, max-age=0'
        response['Pragma'] = 'no-cache'
        response['Expires'] = '0'
        return response
