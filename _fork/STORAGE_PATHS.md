# Assigning storage paths automatically

A storage path decides where the file of a document goes ([FILE_OPERATIONS.md](FILE_OPERATIONS.md)). Each storage path has a **rule** that says when a document gets it automatically (#214). It replaces upstream's "Matching algorithm" in the storage path dialog; everything that was possible there still is.

## The rule of a storage path

In _Attributes → Storage paths → Edit_:

- **Assign automatically** (_Automatisch zuweisen_): switched off, the storage path is only assigned by hand or by a workflow. Filter, assignment and position are kept.
- **Filter:** conditions that a document has to meet, all of them. Without a condition, every document fits.
- **Assignment** (_Zuweisung_):
  - **Always** (_Immer_): every document that the filter matches.
  - **Learned** (_Erlernt_): only if the document also resembles those that have this storage path already. This uses upstream's classifier, which learns from your documents.

| Condition                                 | Meaning                                                                                                                                                    |
| ----------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Content, Title, Original file name        | Any word, all words, exact text, regular expression or fuzzy, as in upstream. In titles and file names `_` separates words, except for regular expressions |
| Correspondent, Document type, Owner       | Is one of, is none of, or is not set                                                                                                                       |
| Has any tag, has all tags, does not have… | The selected tags                                                                                                                                          |
| Date created                              | From and to, both inclusive; one of them is enough                                                                                                         |
| Custom fields                             | The query of the document list and of workflows. If one of its fields is deleted, it matches nothing                                                       |

**Original file name** is the name when the document was added. It does not change when the file is renamed or moved, so an assignment can't change its own input. For the same reason, source and source path are no conditions; a [workflow](INDEXING.md#workflows) can use them.

## Which one wins

The storage paths are in one list (_Order_ above the list of storage paths, by dragging or with the arrows).

1. Rules that are switched off or whose filter does not match drop out, as well as storage paths that the owner of the document may not see.
2. If several **learned** ones are left, Paperless picks the most likely one. Only those compete, plus "none of them"; their probabilities are scaled to 100 %. The best one has to beat "none" and reach `PAPERLESS_CLASSIFIER_MATCH_THRESHOLD`, otherwise no learned one is assigned.
3. The **first** in the list wins: an _Always_ rule, or the learned one that was picked.

An _Always_ rule without conditions matches every document, so nothing below it is ever assigned. The dialogs warn about this. New storage paths are placed at the end, but above such a rule.

If no rule applies, a document keeps the storage path it has.

A learned storage path stays as long as its filter matches and no _Always_ rule above it applies, even if the classifier would decide differently after more training. Files do not move just because of a new training.

## When the rules are checked

After every change of a document: in the web UI, by an app, bulk edit, workflows, AI suggestions, or a task. Once per change, after its workflows; for new documents also before the "Document Added" workflows. An automatic assignment starts no workflows and no further check, so there are no loops. It is in the history of the document with the reason "Storage path rule".

**Inbox tag:** the rules are checked as well, but nothing is assigned. The document shows what it would get; it is assigned when the last inbox tag is removed.

If a rule needs the classifier, the web server leaves the assignment to a background task, so it can take a moment.

**Changing the rules moves nothing.** After saving a rule or the order, the message offers **Check documents again** (_Dokumente neu prüfen_), with a preview of old and new storage paths. Without it, documents follow with their next change.

## Automatic and fixed documents

Below the storage path of a document you see whether it follows the rules.

- **Automatic:** new documents, until somebody else sets the storage path.
- **Fixed** (_Fest_): the storage path was set by hand, in bulk, over the API, on upload or by a workflow or AI action. This includes "none". The rules do not change it any more. Sending back the value a document has already does not fix it.

_Set to automatic_ (_Auf automatisch stellen_) lets the rules decide again, _Fix_ (_Festlegen_) keeps the current storage path. For several documents, use _Actions → Assign storage paths automatically_ in the document list, which shows a preview. If a storage path is deleted, its documents become automatic. Split, merged and rotated documents keep the state of the original.

`document_retagger --storage_path` uses the same rules. It skips fixed documents and those with an inbox tag, also with `--overwrite`. `--use-first` makes no difference, because the order decides.

## After the update

- Existing storage paths keep their behavior and are put in the order used so far, by name: "None" is switched off, "Automatic" becomes learned without conditions, the others get a condition on the content. Those with a text algorithm but without a text never matched anything, and are switched off.
- Documents **with** a storage path are fixed, because it is not known who set it. Those **without** one are automatic, and get one with their next change if a rule applies.
- The update itself moves no file.

## Limits

- At most 5000 documents per check or preview. For more, select parts of them in the document list.
- One rule per storage path, and each condition once. For "or", use the words of a text condition, a regular expression, or a second storage path with the same path.
- The number of moved files that needs a confirmation applies here as well ([Large changes](FILE_OPERATIONS.md#large-changes)).
- Mobile apps and other clients see upstream's matching fields. They can't show all rules, but do not damage them ([API.md](API.md#storage-path-rules)).

## Implementation

- `src/sources/storage_rules.py`: conditions, decision, order, upstream's matching fields. `storage_assignment.py`: state of the documents, when the rules are checked. `storage_rule_fields.py`: serializers.
- Tables `StoragePathRule` (one row per storage path) and `StoragePathAssignment` (per document: automatic or fixed, and the storage path at that time). If a document has another storage path than its row says, somebody else set it. Documents without a row are fixed if they have a storage path, otherwise automatic.
- Changes are collected in upstream's scope for file moves (`documents/file_moves.py`) and looked at when it ends. Upstream code that writes documents with `update()` has to report them (`storage_assignment.document_changed`), unless it sends `post_save` afterwards as the bulk edit does.
