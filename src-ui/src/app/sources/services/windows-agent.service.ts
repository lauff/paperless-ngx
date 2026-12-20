import { HttpClient } from '@angular/common/http'
import { Injectable, inject } from '@angular/core'
import { Observable } from 'rxjs'
import { environment } from 'src/environments/environment'
import { RuleSpec, SourceDrive } from '../data/sources'
import { AgentDevice, AgentShare, PairingCode } from '../data/windows-agent'

export interface EnableShareOptions {
  name?: string
  short_name?: string
  /** Initial path rules; omit to start with the default rules */
  rules?: RuleSpec[]
}

/** Client of /api/sources/agent/: pairing, paired PCs and their folders. */
@Injectable({ providedIn: 'root' })
export class WindowsAgentService {
  private readonly http = inject(HttpClient)

  private url(path: string): string {
    return `${environment.apiBaseUrl}sources/agent/${path}`
  }

  // --- pairing ---

  createPairingCode(): Observable<PairingCode> {
    return this.http.post<PairingCode>(this.url('pairing-codes/'), {})
  }

  /** Polls a code; ``used`` and ``device`` are set once a PC paired with it. */
  getPairingCode(id: number): Observable<PairingCode> {
    return this.http.get<PairingCode>(this.url(`pairing-codes/${id}/`))
  }

  // --- devices ---

  listDevices(): Observable<AgentDevice[]> {
    return this.http.get<AgentDevice[]>(this.url('devices/'))
  }

  renameDevice(id: number, name: string): Observable<AgentDevice> {
    return this.http.patch<AgentDevice>(this.url(`devices/${id}/`), { name })
  }

  /** Invalidates the device token; drives and documents stay. */
  revokeDevice(id: number): Observable<AgentDevice> {
    return this.http.post<AgentDevice>(this.url(`devices/${id}/revoke/`), {})
  }

  // --- shares ---

  /** Creates the share's source (once) or reactivates it, and syncs. */
  enableShare(
    id: number,
    options: EnableShareOptions = {}
  ): Observable<SourceDrive> {
    return this.http.post<SourceDrive>(
      this.url(`shares/${id}/enable/`),
      options
    )
  }

  /** Stops indexing the folder; its documents stay in Paperless. */
  disableShare(id: number): Observable<AgentShare> {
    return this.http.post<AgentShare>(this.url(`shares/${id}/disable/`), {})
  }
}
