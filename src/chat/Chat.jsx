import React from 'react'
import { ChatMessage } from './ChatMessage'
import { ChatSideBar } from './ChatSideBar'
import { ChatOpitons } from './ChatOpitons'
import { ChatList } from './ChatList'
import { KnowledgeBase } from './KnowledgeBase'
import { classnames } from '../components/utils'
import { useGlobal } from './context'
import { useIsMobile } from './hooks'
import { Search } from '@/components'
import styles from './style/chat.module.less'
import { ScrollView } from './component'
import './style.less'

export default function Chat() {
  const { is, setIs } = useGlobal()
  const isMobile = useIsMobile()
  const chatStyle = is.fullScreen ? styles.full : styles.normal
  const onSearch = (e) => {
    console.log(e)
  }

  // Collapse the conversation drawer by default on small screens so the
  // chat takes the full width. Re-runs when crossing the breakpoint.
  React.useEffect(() => {
    if (isMobile) setIs({ sidebar: false })
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isMobile])

  const showDrawer = is.sidebar
  return (
    <div className={classnames(styles.chat, chatStyle, isMobile && styles.mobile)}>
      <div className={styles.chat_inner}>
        <ChatSideBar />
        {
          is.config ?
            <ChatOpitons /> :
            <React.Fragment>
              {
                showDrawer && (
                  <div className={classnames(styles.sider, isMobile && styles.drawer)}>
                    {!is.knowledge ? (
                      <>
                        <div className={styles.search}>
                          <Search onSearch={onSearch} />
                        </div>
                        <ScrollView>
                          <ChatList />
                        </ScrollView>
                      </>
                    ) : (
                      <KnowledgeBase />
                    )}
                  </div>
                )
              }
              {isMobile && showDrawer && (
                <div
                  className={styles.backdrop}
                  onClick={() => setIs({ sidebar: false })}
                />
              )}
              <ChatMessage />
            </React.Fragment>
        }
      </div>
    </div>
  )
}
