import { accountLabel, accountSecondaryName } from './sources'

describe('account labels', () => {
  it('uses the sign-in name and shows the display name second', () => {
    const account = {
      adapter_type: 'onedrive',
      name: 'Markus Lauff',
      username: ' markus@example.test ',
    }
    expect(accountLabel(account)).toBe('markus@example.test')
    expect(accountSecondaryName(account)).toBe('Markus Lauff')
  })

  it('keeps the name without a sign-in name', () => {
    const account = { adapter_type: 'local', name: 'Server', username: '' }
    expect(accountLabel(account)).toBe('Server')
    expect(accountSecondaryName(account)).toBeNull()
  })

  it('keeps the PC name of Windows agents', () => {
    const account = {
      adapter_type: 'windows_agent',
      name: 'Office PC',
      username: 'DESKTOP-1',
    }
    expect(accountLabel(account)).toBe('Office PC')
    expect(accountSecondaryName(account)).toBeNull()
  })

  it('does not repeat a display name equal to the sign-in name', () => {
    const account = {
      adapter_type: 'onedrive',
      name: 'a@example.test',
      username: 'a@example.test',
    }
    expect(accountSecondaryName(account)).toBeNull()
  })
})
