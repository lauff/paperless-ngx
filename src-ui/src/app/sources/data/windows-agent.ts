// Data models of /api/sources/agent/ (Windows agent, see _fork/API.md).
import { SourceMode } from './storage-location'

/** Adapter type key of sources served by a Windows agent. */
export const WINDOWS_AGENT_ADAPTER = 'windows_agent'

export type AgentDeviceStatus =
  'online' | 'offline' | 'paused' | 'update_required' | 'revoked'

export type AgentShareState = 'pending' | 'enabled' | 'disabled'

export interface PairingCode {
  id: number
  /** Display form ``ABCD-EFGH``; only in the answer that creates the code */
  code?: string
  /** ``https://<paperless>/#pair=ABCD-EFGH``, pasted into the agent */
  pair_url?: string
  expires: string
  used: string | null
  device: number | null
}

export interface AgentShare {
  id: number
  device: number
  share_id: string
  name: string
  /** Folder on the PC, e.g. ``D:\Documents`` */
  native_root: string
  file_system: string
  /** Set per folder on the PC; read-only in Paperless */
  uploads_allowed: boolean
  /** Mode of the source, or the one it would get */
  mode: SourceMode
  state: AgentShareState
  /** False once the agent no longer reports the folder */
  present: boolean
  drive: number | null
  drive_name: string | null
  drive_active: boolean | null
  first_seen: string
  last_reported: string | null
}

export interface AgentDevice {
  id: number
  account: number
  owner: number | null
  owner_name?: string | null
  permissions_confirmed?: boolean
  name: string
  device_id: string
  hostname: string
  os: string
  agent_version: string
  protocol_version: number | null
  update_required: boolean
  /** Being removed with its documents in the background */
  removing?: boolean
  status: AgentDeviceStatus
  online: boolean
  paused: boolean
  last_seen: string | null
  connected_since: string | null
  stats: Record<string, unknown>
  revoked: string | null
  created: string
  shares: AgentShare[]
}
