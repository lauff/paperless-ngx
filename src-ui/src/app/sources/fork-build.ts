/**
 * Build shown as version in the sidebar. `.github/workflows/fork-docker-image.yml`
 * replaces the value before it builds the image: the release tag
 * (`vX.Y.Z-fork.N`) or `<tag>-<commit>` for other builds. Empty for local builds.
 */
export const FORK_BUILD: string = ''
