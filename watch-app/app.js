import { BaseApp } from '@zeppos/zml/base-app'
import { fixMessaging } from './lib/messaging-fixes'

App(
  BaseApp({
    globalData: {},
    onCreate() {
      try {
        if (!fixMessaging(this.globalData.messaging)) console.log('[tb] messaging not patched')
      } catch (e) {
        console.log('[tb] messaging patch failed', e)
      }
      console.log('[tb] app create')
    },
    onDestroy() {
      console.log('[tb] app destroy')
    },
  }),
)
