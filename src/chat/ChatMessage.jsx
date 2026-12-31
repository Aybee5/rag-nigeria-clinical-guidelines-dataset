import React from "react";
import {
  Avatar,
  Icon,
  Textarea,
  Loading,
  Tooltip,
  Button,
  Popover,
} from "@/components";
import {
  CopyIcon,
  ScrollView,
  Error,
  EmptyChat,
  ChatHelp,
  AudioRecorder,
} from "./component";
import { MessageRender } from "./MessageRender";
import { ConfigInfo } from "./ConfigInfo";
import { useGlobal } from "./context";
import { useMesssage, useSendKey, useOptions } from "./hooks";
import { dateFormat } from "./utils";
import avatar from "@/assets/images/avatar-gpt.png";
import styles from "./style/message.module.less";
import { classnames } from "../components/utils";

export function MessageHeader() {
  const { is, setIs, clearMessage, options } = useGlobal();
  const { message } = useMesssage();
  const { messages = [] } = message || {};
  const columnIcon = is.sidebar ? "column-close" : "column-open";
  const { setGeneral } = useOptions();

  return (
    <div className={classnames(styles.header)}>
      <Button
        type="icon"
        icon={columnIcon}
        onClick={() => setIs({ sidebar: !is.sidebar })}
      />
      <div className={styles.header_title}>
        {message?.title}
        <div className={styles.length}>{messages.length} messages</div>
      </div>
      <div className={styles.header_bar}>
        <Icon
          className={styles.icon}
          type={options.general.theme}
          onClick={() =>
            setGeneral({
              theme: options.general.theme === "light" ? "dark" : "light",
            })
          }
        />
        <Icon className={styles.icon} type="clear" onClick={clearMessage} />
        <Popover position="bottom" content={<ConfigInfo />}>
          <Icon className={styles.icon} type="more" />
        </Popover>
      </div>
    </div>
  );
}

function SourceCitations({ sources, retrievalConfidence, retrievalMode }) {
  if (!Array.isArray(sources) || sources.length === 0) {
    return null;
  }

  const confidenceClass =
    retrievalConfidence === "high"
      ? styles.confidence_high
      : retrievalConfidence === "medium"
      ? styles.confidence_medium
      : styles.confidence_low;

  return (
    <div className={styles.sources} aria-label="Retrieved guideline sources">
      <div className={styles.sources_header}>
        <span className={styles.sources_title}>Sources</span>
        {retrievalConfidence && (
          <span
            className={classnames(styles.sources_badge, confidenceClass)}
            title={
              retrievalMode
                ? `Retrieval mode: ${retrievalMode}`
                : "Retrieval relevance"
            }
          >
            {retrievalConfidence} relevance
          </span>
        )}
      </div>
      <div className={styles.sources_list}>
        {sources.map((item, idx) => {
          const rank = item.rank ?? idx + 1;
          const label = item.condition_name || item.title || "Guideline";
          const guideline = item.source || "NSTG 2022";
          const itemConf = item.confidence ? ` · Relevance: ${item.confidence}` : "";
          const dotClass =
            item.confidence === "high"
              ? styles.dot_high
              : item.confidence === "medium"
              ? styles.dot_medium
              : styles.dot_low;
          return (
            <span
              key={`${rank}-${label}`}
              className={styles.source_chip}
              title={`${guideline}${itemConf}`}
            >
              <span className={classnames(styles.source_dot, dotClass)} />
              <span className={styles.source_rank}>{rank}.</span>
              <span className={styles.source_name}>{label}</span>
              <span className={styles.source_guideline}>({guideline})</span>
            </span>
          );
        })}
      </div>
    </div>
  );
}

export function MessageItem(props) {
  const {
    index,
    content,
    sentTime,
    role,
    sources,
    retrievalConfidence,
    retrievalMode,
  } = props;
  const { removeMessage } = useGlobal();
  return (
    <div className={classnames(styles.item, styles[role])}>
      <Avatar src={role !== "user" && avatar} />
      <div className={classnames(styles.item_content, styles[`item_${role}`])}>
        <div className={styles.item_inner}>
          <div className={styles.item_tool}>
            <div className={styles.item_date}>{dateFormat(sentTime)}</div>
            <div className={styles.item_bar}>
              <Tooltip text="Remove Messages">
                <Icon
                  className={styles.icon}
                  type="trash"
                  onClick={() => removeMessage(index)}
                />
              </Tooltip>
              {role === "user" ? (
                <React.Fragment>
                  <Icon className={styles.icon} type="reload" />
                  <Icon className={styles.icon} type="editor" />
                </React.Fragment>
              ) : (
                <CopyIcon value={content} />
              )}
            </div>
          </div>
          <MessageRender>{content}</MessageRender>
          {role !== "user" && (
            <SourceCitations
              sources={sources}
              retrievalConfidence={retrievalConfidence}
              retrievalMode={retrievalMode}
            />
          )}
        </div>
      </div>
    </div>
  );
}

export function MessageBar() {
  const {
    sendMessage,
    setMessage,
    is,
    options,
    setIs,
    typeingMessage,
    clearTypeing,
    stopResonse,
  } = useGlobal();
  useSendKey(sendMessage, options.general.command);

  const handleTranscription = (text) => {
    setMessage(text);
  };

  return (
    <div className={styles.bar}>
      {is.thinking && (
        <div className={styles.bar_tool}>
          <div className={styles.bar_loading}>
            <div className="flex-c">
              <span>Thinking</span> <Loading />
            </div>
            <Button
              size="min"
              className={styles.stop}
              onClick={stopResonse}
              icon="stop"
            >
              Stop Response
            </Button>
          </div>
        </div>
      )}
      <div className={styles.bar_inner}>
        <div className={styles.bar_type}>
          <Textarea
            transparent={true}
            rows="3"
            value={typeingMessage?.content || ""}
            onFocus={() => setIs({ inputing: true })}
            onBlur={() => setIs({ inputing: false })}
            placeholder="Enter something..."
            onChange={setMessage}
            onSubmit={sendMessage}
          />
        </div>
        <div className={styles.bar_icon}>
          {typeingMessage?.content && (
            <Tooltip text="clear">
              <Icon
                className={styles.icon}
                type="cancel"
                onClick={clearTypeing}
              />
            </Tooltip>
          )}
          {/* <Tooltip text="Voice input">
            <AudioRecorder onTranscription={handleTranscription} />
          </Tooltip> */}
          <Icon className={styles.icon} type="send" onClick={sendMessage} />
        </div>
      </div>
    </div>
  );
}

export function MessageContainer() {
  const { options } = useGlobal();
  const { message } = useMesssage();
  const { messages = [] } = message || {};

  return (
    <React.Fragment>
      {messages?.length ? (
        <div className={styles.container}>
          {messages.map((item, index) => (
            <MessageItem key={item.id ?? index} index={index} {...item} />
          ))}
          {message?.error && <Error />}
        </div>
      ) : (
        <ChatHelp />
      )}
    </React.Fragment>
  );
}

export function ChatMessage() {
  const { is } = useGlobal();
  return (
    <React.Fragment>
      <div className={styles.message}>
        <MessageHeader />
        <ScrollView>
          <MessageContainer />
          {is.thinking && <Loading />}
        </ScrollView>
        <MessageBar />
      </div>
    </React.Fragment>
  );
}
