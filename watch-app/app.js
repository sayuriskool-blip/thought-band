import { BaseApp } from '@zeppos/zml/base-app'

App(
  BaseApp({
    globalData: {},
    onCreate() {
      console.log('[tb] app create')
    },
    onDestroy() {
      console.log('[tb] app destroy')
    },
  }),
)
