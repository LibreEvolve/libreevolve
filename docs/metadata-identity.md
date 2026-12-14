# Offline bibliographic identity comparison

`python -m libreevolve.metadata_identity candidate.json receipt.json record.json`
compares a candidate's title, ordered author names, DOI and edition with a
retained Crossref Works API response. It prints JSON and exits nonzero for a
mismatch, missing or ambiguous fields, malformed input, or changed record bytes.
It does not fetch records or make model calls.

The candidate is an object containing `title`, `authors` (a nonempty ordered
array of `given family` strings), `doi`, and `edition` (a string). The receipt
is a separate object with `url` and lowercase `sha256`, the hash of the exact
record bytes. The URL must be the Crossref Works endpoint for the candidate DOI.
The record must contain Crossref's `message.title`, `message.author`,
`message.DOI`, and `message.edition-number`. The comparison is exact and deliberately
fails closed if an author has no given and family name, if multiple titles are
present, or if an edition number is absent. A `version` field is not an edition. Such
records need manual review; absence of an edition is not proof of a mismatch. This limited format is not suitable for
all Crossref records and does not establish licensing or source-byte identity.

Obtain the response from the official endpoint and independently record its
hash; review the response and its rights before retention or publication. A
URL and hash supplied alongside a file do not authenticate its origin. Keep
receipts separate from source-byte manifests and rights evidence. The fictional
unit controls demonstrate behavior only: they do not establish coverage of any
real catalog or scientific result.
