"""Hash Mongo collection snapshots while preserving BSON document field order."""
from hashlib import sha256
import json


def catalog_bytes(catalog):
    # Collection enumeration order is incidental. The order inside each BSON
    # document includes the order of fields in a compound index key.
    return json.dumps(dict(sorted(catalog.items())), ensure_ascii=True,
                      separators=(',', ':')).encode('ascii')


def catalog_sha256(catalog):
    return sha256(catalog_bytes(catalog)).hexdigest()
