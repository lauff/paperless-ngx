# Workflow triggers of the fork

In addition to upstream's triggers, a workflow can start when a tag changes (#207). Limiting triggers to a source and a source path is described in [INDEXING.md](INDEXING.md#workflows).

## Tag Assigned and Tag Removed

| Trigger (German)                | Starts when                                                                    |
| ------------------------------- | ------------------------------------------------------------------------------ |
| Tag Assigned (_Tag zugewiesen_) | One of the selected tags is assigned to a document that did not have it before |
| Tag Removed (_Tag entfernt_)    | One of the selected tags is removed from a document that had it before         |

**How to use it:** add a trigger in the workflow dialog, select one of the two types and at least one tag. All filters of _Document Added_ are available, including source and source path. They are checked after the change, so with _Tag Removed_ the document no longer has the tag.

The difference to _Document Updated_ with the filter "Has any of these tags": that trigger only checks whether the document has the tag and runs again on every later change. The two triggers here only react to the change itself.

### What counts as a change

| Way                                                                                                                                | Starts the triggers                         |
| ---------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------- |
| Editing a document in the web UI, an app or over the REST API                                                                      | Yes                                         |
| Bulk edit                                                                                                                          | Yes, for each document that changed         |
| New documents: tags from the upload, mail rules, _Consumption Started_ workflows, inbox tags and automatic matching                | Yes, as soon as the document is stored      |
| Actions of other workflows, also applied AI suggestions                                                                            | Yes, see [below](#chains-and-loops)         |
| `document_retagger`                                                                                                                | Yes, for tags that are different afterwards |
| Django admin, scripts                                                                                                              | Yes, in a background task                   |
| [Nested tags](../docs/usage.md): parents that are added, children that are removed with their parent, a tag that gets a new parent | Yes, for every tag that really changed      |
| Deleting a tag or a document                                                                                                       | No                                          |
| Importing an export; merging or splitting documents of a source                                                                    | No                                          |

Adding and removing the same tag in one step (one edit, or the actions of one workflow) is no change.

### Chains and loops

A workflow may assign a tag that starts the next workflow. So that this always ends, **each workflow runs at most once per document for one original change**. This also holds for a workflow with several triggers: if _Document Updated_ already started it, the tag of the same edit does not start it again.

A workflow that removes its own tag at the end can be started again by assigning the tag once more.

### Limits

- If all selected tags are deleted, the trigger does not start any more, instead of reacting to every tag. The dialog shows a hint.
- The workflows run after the change is stored. If one of them fails, the change stays and the other workflows still run; the error is in the log.
- "Run workflow" on selected documents needs a _Manual_ trigger, as before.

### REST API

See [API.md](API.md#tag-triggers).

## Implementation

- `src/sources/tag_triggers.py`: collecting the changes, matching and running. Its docstring describes the steps.
- `src/sources/tag_trigger_fields.py`: the API fields. The tags are stored in `sources.TagTrigger`; upstream's `WorkflowTrigger` and its migrations stay unchanged, the two types are only added to the choices of the serializer.
- Code that writes `Document.tags.through` directly (`bulk_create`, `QuerySet.delete`) is not reported by Django. It has to call `record_added` or `record_removal`. Check this after merging an upstream release: `git grep -n "tags.through" src/documents`.
- Upstream functions that edit documents carry `@collects_tag_changes`, so that the workflows start after their last write.
