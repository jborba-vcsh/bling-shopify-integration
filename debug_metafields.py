import requests, json, os
from dotenv import load_dotenv
load_dotenv()
creds = json.loads(os.environ['SHOPIFY'])
token = creds['SHOPIFY_BR_ACCESS_TOKEN']
domain = creds['SHOPIFY_BR_DOMAIN']
url = f'https://{domain}.myshopify.com/admin/api/2025-07/graphql.json'
headers = {'X-Shopify-Access-Token': token, 'Content-Type': 'application/json'}

query = """
{
  orders(first:1, query:"name:#VS51614") {
    edges { node {
      name email
      metafields(first:30) {
        edges { node { namespace key value } }
      }
    }}
  }
}
"""
r = requests.post(url, headers=headers, json={'query': query})
data = r.json()
print('RAW:', json.dumps(data)[:500])
order = data['data']['orders']['edges'][0]['node']
print('Email:', order['email'])
print('Metafields:')
for e in order['metafields']['edges']:
    n = e['node']
    val = (n['value'] or '')[:60]
    print(f"  {n['namespace']}.{n['key']} = {repr(val)}")
