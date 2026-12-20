"""Windows agent source adapter (epic #95).

A small program on a Windows PC (repository lauff/paperless-windows-agent)
shares folders over one outbound WebSocket. This app pairs such agents,
keeps their connections and exposes every enabled shared folder as a
``SourceDrive`` of adapter type ``windows_agent``. The protocol is defined in
``_fork/WINDOWS_AGENT_PROTOCOL.md``.

Nothing in this app moves, renames, overwrites or deletes files on the PC:
the protocol has no message for it. The only write is ``upload``, which the
agent turns into a new file in a share where the user allowed uploads.
"""
