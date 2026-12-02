import { FormControl, FormDescription, FormField, FormItem, FormLabel, FormMessage } from '@/components/ui/form'
import { Input } from '@/components/ui/input'
import { Switch } from '@/components/ui/switch'
import { Globe } from 'lucide-react'
import { UseFormReturn } from 'react-hook-form'
import { useTranslation } from 'react-i18next'
import { type SubscriptionFormData } from './subscription-settings-schema'

interface SubscriptionExternalSubSectionProps {
  form: UseFormReturn<SubscriptionFormData>
}

export function SubscriptionExternalSubSection({ form }: SubscriptionExternalSubSectionProps) {
  const { t } = useTranslation()
  const isEnabled = form.watch('external_sub_enabled')

  return (
    <div className="space-y-4">
      <div className="space-y-1">
        <div className="flex items-center gap-2">
          <Globe className="text-primary h-4 w-4" />
          <h3 className="text-base font-semibold">
            {t('settings.subscriptions.externalSub.title', { defaultValue: 'External Upstream Subscription (HWID)' })}
          </h3>
        </div>
        <p className="text-muted-foreground text-sm">
          {t('settings.subscriptions.externalSub.description', {
            defaultValue:
              'Automatically fetch live proxy configs from an external upstream subscription URL (with x-hwid header support) whenever users create or refresh their subscription.',
          })}
        </p>
      </div>

      <div className="grid grid-cols-1 gap-4 rounded-lg border p-4">
        <FormField
          control={form.control}
          name="external_sub_enabled"
          render={({ field }) => (
            <FormItem className="flex flex-row items-center justify-between rounded-lg border p-3">
              <div className="space-y-0.5 pr-4">
                <FormLabel className="text-sm font-medium">
                  {t('settings.subscriptions.externalSub.enableLabel', {
                    defaultValue: 'Enable External Upstream Subscription',
                  })}
                </FormLabel>
                <FormDescription className="text-xs">
                  {t('settings.subscriptions.externalSub.enableDescription', {
                    defaultValue: 'Serve only live nodes pulled from the external subscription URL instead of local nodes.',
                  })}
                </FormDescription>
              </div>
              <FormControl>
                <Switch checked={Boolean(field.value)} onCheckedChange={field.onChange} />
              </FormControl>
            </FormItem>
          )}
        />

        <FormField
          control={form.control}
          name="external_sub_url"
          render={({ field }) => (
            <FormItem>
              <FormLabel>
                {t('settings.subscriptions.externalSub.urlLabel', { defaultValue: 'Upstream Subscription URL' })}
              </FormLabel>
              <FormControl>
                <Input
                  dir="ltr"
                  placeholder={t('settings.subscriptions.externalSub.urlPlaceholder', {
                    defaultValue: 'https://example.com/sub/...',
                  })}
                  disabled={!isEnabled}
                  {...field}
                  value={field.value || ''}
                />
              </FormControl>
              <FormMessage />
            </FormItem>
          )}
        />

        <FormField
          control={form.control}
          name="external_sub_hwid"
          render={({ field }) => (
            <FormItem>
              <FormLabel>
                {t('settings.subscriptions.externalSub.hwidLabel', { defaultValue: 'Custom x-hwid Header (Optional)' })}
              </FormLabel>
              <FormControl>
                <Input
                  dir="ltr"
                  placeholder={t('settings.subscriptions.externalSub.hwidPlaceholder', {
                    defaultValue: 'Leave empty to use an automatic stable HWID',
                  })}
                  disabled={!isEnabled}
                  {...field}
                  value={field.value || ''}
                />
              </FormControl>
              <FormDescription className="text-xs">
                {t('settings.subscriptions.externalSub.hwidHint', {
                  defaultValue: 'Sent as the x-hwid header when fetching HWID-protected upstream subscriptions.',
                })}
              </FormDescription>
              <FormMessage />
            </FormItem>
          )}
        />
      </div>
    </div>
  )
}
