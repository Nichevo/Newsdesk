"""Read Newsdesk from another Python program, through its API (/api/v1).

    from newsdesk_client import Client
    nd = Client()
    for s in nd.stories(days=1, limit=5):
        print(s["score"], s["title"], s["link"])

Only Python's own library is needed, so this folder can simply be copied beside another tool's code.
"""

from newsdesk_client.client import Client, NewsdeskError

__all__ = ["Client", "NewsdeskError"]
