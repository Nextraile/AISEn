import json


class FakeRecord:
    def __init__(
        self, metadata, identifier=None, datestamp=None, deleted=False, sets=None
    ):
        self.metadata = metadata
        self.deleted = deleted
        if identifier is not None or datestamp is not None or sets is not None:
            self.header = type(
                "Header",
                (),
                {
                    "identifier": identifier,
                    "datestamp": datestamp,
                    "setSpecs": list(sets or []),
                },
            )()


def make_metadata(title, description, url="http://x/1.pdf", creators=None, date=None):
    metadata = {
        "title": [title],
        "description": [description],
        "identifier": [url],
        "creator": creators if creators is not None else ["A", "B"],
    }
    if date is not None:
        metadata["date"] = [date]
    return metadata


def write_documents(path, items):
    path.write_text(json.dumps(items), encoding="utf-8")
    return path
