import { AppFrameComponent } from 'src/app/components/app-frame/app-frame.component'
import { FORK_BUILD } from './fork-build'
import { forkVersionLabel } from './fork-version'

describe('forkVersionLabel', () => {
  it('shows the tag of a fork release', () => {
    expect(forkVersionLabel('3.6.2', 'prod', 'v3.6.2-fork.8')).toEqual(
      'v3.6.2-fork.8'
    )
  })

  it.each(['dev-abc1234', 'v3.6.2-fork.9-abc1234', 'fix-x-abc1234'])(
    'does not show the build %s as a release',
    (build) => {
      expect(forkVersionLabel('3.6.2', 'prod', build)).toEqual(
        `v3.6.2 #${build}`
      )
    }
  )

  it('shows the build only once if the environment is tagged, too', () => {
    expect(forkVersionLabel('3.6.2', 'fix-x-abc1234', 'fix-x-abc1234')).toEqual(
      'v3.6.2 #fix-x-abc1234'
    )
  })

  it('keeps the upstream label for local builds', () => {
    expect(FORK_BUILD).toEqual('')
    expect(forkVersionLabel('3.6.2', 'prod')).toEqual('v3.6.2')
    expect(forkVersionLabel('3.6.2', 'dev')).toEqual('v3.6.2 #dev')
  })

  it('is used by the app frame', () => {
    const versionString = Object.getOwnPropertyDescriptor(
      AppFrameComponent.prototype,
      'versionString'
    ).get.call({ versionSetting: () => '3.6.2' })
    expect(versionString).toEqual('Paperless-ngx v3.6.2 #dev')
  })
})
