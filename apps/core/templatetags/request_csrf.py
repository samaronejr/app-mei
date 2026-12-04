"""The request's CSRF token, for a partial its callers include with `only`.

`{% include ... only %}` renders with a fresh context, which drops what the context
processors added, `csrf_token` among them, so `{% csrf_token %}` inside renders nothing
and the form's POST is refused with 403. The `RequestContext` itself survives the
isolation, so the partial can re-derive the token from it, lazily, exactly as
`django.template.context_processors.csrf` does.
"""

from django import template
from django.template.context import Context
from django.template.context_processors import csrf

register = template.Library()


@register.simple_tag(takes_context=True)
def request_csrf_token(context: Context) -> object:
    """Return this request's token, or nothing for a render outside any request."""
    request = getattr(context, "request", None)
    if request is None:
        return ""
    return csrf(request)["csrf_token"]
