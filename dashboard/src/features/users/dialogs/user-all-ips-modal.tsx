import { useState, useEffect, useMemo, useCallback } from 'react'
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { useTranslation } from 'react-i18next'
import { useUserOnlineIpListAllNodes, useGetNodesSimple } from '@/service/api'
import { cn } from '@/lib/utils'
import useDirDetection from '@/hooks/use-dir-detection'
import { useClipboard } from '@/hooks/use-clipboard'
import { Network, RefreshCw, AlertCircle, Server } from 'lucide-react'
import { toast } from 'sonner'
import { ScrollArea } from '@/components/ui/scroll-area'
import { Separator } from '@/components/ui/separator'
import { Skeleton } from '@/components/ui/skeleton'
import React from 'react'

interface UserAllIPsModalProps {
  isOpen: boolean
  onOpenChange: (open: boolean) => void
  userId: number
  username: string
}

interface NodeIPCardProps {
  nodeId: string
  nodeName: string
  ips: { [key: string]: number }
}

const NodeIPCard = React.memo(({ nodeId, nodeName, ips }: NodeIPCardProps) => {
  const { t } = useTranslation()
  const dir = useDirDetection()
  const { copy } = useClipboard()

  const handleCopyIP = useCallback(
    async (ip: string) => {
      await copy(ip)
      toast.success(t('userAllIPs.ipCopied', { defaultValue: 'IP address copied to clipboard' }))
    },
    [copy, t],
  )

  const ipEntries = useMemo(() => {
    return Object.entries(ips)
      .map(([rawKey, timestamp]) => {
        let tsNum = Number(timestamp)
        if (tsNum < 1e12) tsNum = tsNum * 1000
        const date = new Date(tsNum)
        const timeString = date.toLocaleTimeString([], {
          hour: '2-digit',
          minute: '2-digit',
          second: '2-digit',
        })

        let ip = ''
        let deviceName = ''
        let deviceModel = ''
        let deviceMeta = ''
        if (rawKey.includes(' | ')) {
          const parts = rawKey.split(' | ')
          ip = parts[0].trim()
          if (parts.length >= 3) {
            deviceName = parts[1].trim()
            deviceModel = parts[2].trim()
            deviceMeta = parts
              .slice(3)
              .map(p => p.trim())
              .filter(Boolean)
              .join(' • ')
          } else {
            deviceName = parts.slice(1).join(' | ').trim()
          }
        } else {
          const isIpLike = /^(\d{1,3}\.){3}\d{1,3}$/.test(rawKey.trim()) || /^[a-fA-F0-9:]+$/.test(rawKey.trim())
          if (isIpLike) {
            ip = rawKey.trim()
          } else {
            deviceName = rawKey.trim()
          }
        }

        return { rawKey, ip, deviceName, deviceModel, deviceMeta, timestamp: tsNum, timeString }
      })
      .sort((a, b) => b.timestamp - a.timestamp)
  }, [ips])

  const totalIPs = useMemo(() => {
    return Object.keys(ips).length
  }, [ips])

  return (
    <Card className="hover:bg-accent/40 transition-colors border border-border/60">
      <CardHeader className="pb-3">
        <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
          <CardTitle className="flex items-center gap-2 text-sm font-medium">
            <Server className="text-primary h-4 w-4" />
            <span className="break-all" dir="ltr">
              {nodeName || t('userAllIPs.nodeId', { defaultValue: 'Node #{{nodeId}}', nodeId })}
            </span>
          </CardTitle>
          <Badge dir={dir} variant="secondary" className="text-xs px-2 py-0.5 font-medium">
            {totalIPs === 1
              ? t('userAllIPs.connectedDeviceOne', { defaultValue: '1 Connected Device' })
              : t('userAllIPs.connectedDevices', {
                  defaultValue: '{{count}} Connected Devices',
                  count: totalIPs,
                })}
          </Badge>
        </div>
      </CardHeader>
      <CardContent className="pt-0">
        <div className="space-y-2">
          <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
            {ipEntries.map(({ rawKey, ip, deviceName, deviceModel, deviceMeta, timeString }) => (
              <div
                key={rawKey}
                className="bg-accent/30 hover:bg-accent/60 border border-border/40 rounded-lg p-3 transition-all duration-150 flex flex-col justify-between gap-2 shadow-xs"
              >
                <div className="flex items-start justify-between gap-2">
                  <div className="flex flex-col gap-0.5 min-w-0 flex-1">
                    <div
                      className="text-sm font-semibold text-foreground truncate"
                      title={deviceName || t('userAllIPs.connectedDevice', { defaultValue: 'Connected Device' })}
                    >
                      {deviceName ? (
                        deviceName
                      ) : (
                        <span className="flex items-center gap-1.5">
                          <span>📱</span>
                          <span>{t('userAllIPs.connectedDevice', { defaultValue: 'Connected Device' })}</span>
                        </span>
                      )}
                    </div>
                    {(deviceModel || deviceMeta) && (
                      <div className="text-[11px] text-muted-foreground flex flex-wrap items-center gap-x-1.5 gap-y-0.5 truncate">
                        {deviceModel && (
                          <span className="font-mono text-foreground/80" dir="ltr">
                            {t('userAllIPs.deviceModel', { defaultValue: 'Model' })}: {deviceModel}
                          </span>
                        )}
                        {deviceModel && deviceMeta && <span>•</span>}
                        {deviceMeta && <span className="truncate">{deviceMeta}</span>}
                      </div>
                    )}
                    <div className="flex items-center gap-2 pt-0.5">
                      {ip && ip !== 'Active' ? (
                        <span
                          className="font-mono text-xs text-primary/90 hover:text-primary hover:underline cursor-pointer font-medium select-all transition-colors"
                          dir="ltr"
                          onClick={() => handleCopyIP(ip)}
                          title={t('userAllIPs.clickToCopy', { defaultValue: 'Click to copy IP address' })}
                        >
                          {ip}
                        </span>
                      ) : (
                        <span className="text-xs text-emerald-500 font-mono font-medium flex items-center gap-1">
                          <span className="h-1.5 w-1.5 rounded-full bg-emerald-500 inline-block"></span>
                          <span>{t('userAllIPs.liveConnection', { defaultValue: 'Active Connection' })}</span>
                        </span>
                      )}
                    </div>
                  </div>
                  <span className="relative flex h-2 w-2 mt-1 shrink-0">
                    <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-emerald-400 opacity-75" />
                    <span className="relative inline-flex rounded-full h-2 w-2 bg-emerald-500" />
                  </span>
                </div>

                <div dir={dir} className="flex items-center justify-between text-[11px] text-muted-foreground border-t border-border/30 pt-1.5">
                  <span>{t('userAllIPs.lastSeen', { defaultValue: 'Last seen' })}</span>
                  <span className="font-mono" dir="ltr">{timeString}</span>
                </div>
              </div>
            ))}
          </div>
        </div>
      </CardContent>
    </Card>
  )
})

NodeIPCard.displayName = 'NodeIPCard'

const LoadingState = React.memo(() => {
  return (
    <div className="space-y-3">
      {Array.from({ length: 2 }).map((_, index) => (
        <div key={index} className="bg-card rounded-lg border p-4">
          <div className="mb-3 flex items-center justify-between gap-3">
            <div className="flex items-center gap-2">
              <Skeleton className="h-4 w-4 rounded-full" />
              <Skeleton className="h-4 w-32" />
            </div>
            <Skeleton className="h-5 w-16 rounded-full" />
          </div>
          <div className="space-y-2">
            <Skeleton className="h-8 w-full" />
            <Skeleton className="h-8 w-full" />
          </div>
        </div>
      ))}
    </div>
  )
})

LoadingState.displayName = 'LoadingState'

const ErrorState = React.memo(({ message }: { message: string }) => {
  const dir = useDirDetection()

  return (
    <div className="text-muted-foreground flex h-32 flex-col items-center justify-center gap-2 px-4 text-center">
      <AlertCircle className="h-5 w-5" />
      <span className="text-sm" dir={dir}>
        {message}
      </span>
    </div>
  )
})

ErrorState.displayName = 'ErrorState'

const EmptyState = React.memo(({ message }: { message: string }) => {
  const dir = useDirDetection()

  return (
    <div className="text-muted-foreground flex h-32 flex-col items-center justify-center gap-2 px-4 text-center">
      <Network className="h-5 w-5" />
      <span className="text-sm" dir={dir}>
        {message}
      </span>
    </div>
  )
})

EmptyState.displayName = 'EmptyState'

export default function UserAllIPsModal({ isOpen, onOpenChange, userId, username }: UserAllIPsModalProps) {
  const { t } = useTranslation()
  const dir = useDirDetection()
  const [refreshing, setRefreshing] = useState(false)
  const userCloseRef = React.useRef(false)

  useEffect(() => {
    if (!isOpen) {
      setRefreshing(false)
    }
  }, [isOpen])

  const { data: nodesResponse } = useGetNodesSimple(
    { all: true },
    {
      query: {
        enabled: isOpen,
        staleTime: 5 * 60 * 1000,
      },
    },
  )
  const nodeNameMap = useMemo(() => {
    const map: { [nodeId: string]: string } = {}
    const nodesData = nodesResponse?.nodes || []
    if (nodesData && Array.isArray(nodesData)) {
      nodesData.forEach(node => {
        map[String(node.id)] = node.name
      })
    }
    return map
  }, [nodesResponse])

  const userIPsQueryOptions = useMemo(
    () => ({
      query: {
        enabled: !!(isOpen && userId),
        refetchInterval: (query: any) => {
          if (!isOpen || query.state.error) {
            return false
          }
          return 3000
        },
      },
    }),
    [isOpen, userId],
  )
  const { data: userIPsData, isLoading, error, refetch: refetchIPs } = useUserOnlineIpListAllNodes(userId, userIPsQueryOptions)

  const handleError = useCallback(
    (error: any) => {
      const errorMessage = error?.message || 'Unknown error occurred'
      if (errorMessage.includes('User not found')) {
        toast.error(
          t('userAllIPs.userNotFound', {
            defaultValue: 'User "{{username}}" not found or currently offline',
            username,
          }),
        )
      } else {
        toast.error(
          t('userAllIPs.errorLoading', {
            defaultValue: 'Unable to load IP addresses: {{message}}',
            message: errorMessage,
          }),
        )
      }
    },
    [t, username],
  )

  useEffect(() => {
    if (error && isOpen) {
      handleError(error)
    }
  }, [error, isOpen, handleError])

  const handleRefresh = useCallback(async () => {
    setRefreshing(true)
    try {
      await refetchIPs()
      toast.success(t('userAllIPs.refreshed', { defaultValue: 'IP addresses updated' }))
    } catch (error) {
      toast.error(t('userAllIPs.refreshFailed', { defaultValue: 'Failed to refresh IP addresses' }))
    } finally {
      setRefreshing(false)
    }
  }, [refetchIPs, t])

  const transformedData = useMemo(() => {
    if (!userIPsData || typeof userIPsData !== 'object') return null

    const nodes: { nodeId: string; nodeName: string; ips: { [key: string]: number } }[] = []

    if (userIPsData.nodes && typeof userIPsData.nodes === 'object') {
      Object.entries(userIPsData.nodes).forEach(([nodeId, ipList]) => {
        if (ipList && ipList.ips && typeof ipList.ips === 'object') {
          const validIps: { [key: string]: number } = {}
          Object.entries(ipList.ips).forEach(([ip, ts]) => {
            if (ip && !['127.0.0.1', '::1', 'localhost'].includes(ip.toLowerCase())) {
              validIps[ip] = ts
            }
          })
          if (Object.keys(validIps).length > 0) {
            nodes.push({
              nodeId,
              nodeName: nodeNameMap[nodeId] || nodeId,
              ips: validIps,
            })
          }
        }
      })
    }

    return nodes.length > 0 ? nodes : null
  }, [userIPsData, nodeNameMap])

  const renderIPList = useCallback(() => {
    if (isLoading) {
      return <LoadingState />
    }

    if (error) {
      return (
        <ErrorState
          message={t('userAllIPs.errorLoading', {
            defaultValue: 'Unable to load IP addresses. Please try again.',
          })}
        />
      )
    }

    if (!transformedData || transformedData.length === 0) {
      return (
        <EmptyState
          message={t('userAllIPs.noIPs', {
            defaultValue: 'No active IP addresses found. This user may not be currently connected to any nodes.',
          })}
        />
      )
    }

    return (
      <div className="space-y-3">
        {transformedData.map(({ nodeId, nodeName, ips }) => (
          <NodeIPCard key={nodeId} nodeId={nodeId} nodeName={nodeName} ips={ips} />
        ))}
      </div>
    )
  }, [isLoading, error, transformedData, t])

  const dialogTitle = useMemo(() => {
    return t('userAllIPs.title', {
      defaultValue: 'IP Addresses - {{username}}',
      username,
    })
  }, [username, t])

  const handleOpenChange = useCallback(
    (open: boolean) => {
      if (open) {
        onOpenChange(true)
        return
      }

      // Always allow closing - user should be able to close the dialog
      userCloseRef.current = false
      onOpenChange(false)
    },
    [onOpenChange],
  )

  return (
    <Dialog open={isOpen} onOpenChange={handleOpenChange}>
      <DialogContent
        className="flex h-[90vh] max-w-full flex-col sm:h-[600px] sm:max-w-2xl"
        onInteractOutside={() => {
          userCloseRef.current = true
          onOpenChange(false)
        }}
        onEscapeKeyDown={() => {
          userCloseRef.current = true
          onOpenChange(false)
        }}
      >
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <Network className="h-5 w-5" />
            <span>{dialogTitle}</span>
          </DialogTitle>
          <DialogDescription className="sr-only">
            {t('userAllIPs.description', {
              defaultValue: 'View all IP addresses associated with user {{username}} across all nodes',
              username,
            })}
          </DialogDescription>
        </DialogHeader>

        <div className="flex flex-col gap-2 sm:flex-row sm:justify-end">
          <Button variant="outline" onClick={handleRefresh} disabled={refreshing || isLoading} className="flex-1 sm:flex-none">
            <RefreshCw className={cn('h-4 w-4', refreshing && 'animate-spin')} />
            <span className={cn(dir === 'rtl' ? 'mr-2' : 'ml-2')}>{t('userAllIPs.refresh', { defaultValue: 'Refresh' })}</span>
          </Button>
        </div>

        <Separator />

        <div className="flex-1 overflow-hidden">
          <ScrollArea className="h-full">
            <div className="p-1">{renderIPList()}</div>
          </ScrollArea>
        </div>

        {isOpen && (
          <div className="text-muted-foreground flex items-center justify-center gap-2 border-t py-2 text-center text-xs">
            <Network className="inline h-3 w-3" />
            <span dir={dir}>
              {t('userAllIPs.autoRefresh', {
                defaultValue: 'Auto-refresh: every {{seconds}} seconds',
                seconds: 3,
              })}
            </span>
          </div>
        )}
      </DialogContent>
    </Dialog>
  )
}
