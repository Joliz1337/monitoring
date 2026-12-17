import { useTranslation } from 'react-i18next'
import type { AddressRole } from '../utils/nodeAddresses'

export function useAddressRole(): AddressRole {
  const { t } = useTranslation()
  return owner => owner.extra_number === null
    ? t('haproxy_configs.addresses_primary')
    : t('haproxy_configs.target_extra', { number: owner.extra_number })
}
