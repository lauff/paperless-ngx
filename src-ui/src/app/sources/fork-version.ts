import { FORK_BUILD } from './fork-build'

const FORK_RELEASE = /^v\d+\.\d+\.\d+-fork\.\d+$/

/**
 * Version label for the sidebar. Fork releases show their tag; every other
 * build shows the upstream version plus a `#` marker, so it cannot be mistaken
 * for a release. Display only: the API and the update check use the upstream
 * version.
 */
export function forkVersionLabel(
  upstreamVersion: string,
  environmentTag: string,
  build: string = FORK_BUILD
): string {
  if (FORK_RELEASE.test(build)) {
    return build
  }
  const marker = build || (environmentTag === 'prod' ? '' : environmentTag)
  return `v${upstreamVersion}${marker ? ` #${marker}` : ''}`
}
