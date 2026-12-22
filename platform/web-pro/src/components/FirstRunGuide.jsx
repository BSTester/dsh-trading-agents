// 首次使用分步引导：右下角浮层，不遮罩全页，可跳过、可从顶栏重新打开。
import React from "react";
import { Button, Space, Tag, Typography } from "antd";
import {
  GUIDE_STEPS,
  clampStep,
  readGuideState,
  shouldAutoOpen,
  writeGuideState,
} from "../lib/first-run-guide.js";

const { Text, Title } = Typography;

function storageOrNull() {
  try {
    return window.localStorage;
  } catch {
    return null;
  }
}

export function useFirstRunGuide() {
  const [state, setState] = React.useState(() => readGuideState(storageOrNull()));
  const [open, setOpen] = React.useState(() => shouldAutoOpen(readGuideState(storageOrNull())));

  const persist = React.useCallback((next) => {
    const saved = writeGuideState(storageOrNull(), next);
    setState(saved);
    return saved;
  }, []);

  const openGuide = React.useCallback((step = 0) => {
    persist({ status: "pending", step: clampStep(step) });
    setOpen(true);
  }, [persist]);

  const closeAs = React.useCallback((status) => {
    persist({ status, step: state.step });
    setOpen(false);
  }, [persist, state.step]);

  const setStep = React.useCallback((step) => {
    persist({ status: "pending", step: clampStep(step) });
  }, [persist]);

  return { open, state, openGuide, closeAs, setStep };
}

export default function FirstRunGuide({
  open,
  step,
  currentPage,
  onStepChange,
  onNavigate,
  onSkip,
  onFinish,
}) {
  if (!open) return null;
  const index = clampStep(step);
  const item = GUIDE_STEPS[index];
  const onTargetPage = currentPage === item.page;
  const last = index === GUIDE_STEPS.length - 1;

  return (
    <aside
      className="first-run-guide"
      role="dialog"
      aria-modal="false"
      aria-labelledby="first-run-guide-title"
      aria-describedby="first-run-guide-goal"
    >
      <div className="first-run-guide-head">
        <Space size={8} wrap>
          <Tag color="blue">{`第 ${index + 1} / ${GUIDE_STEPS.length} 步`}</Tag>
          <Text type="secondary" style={{ fontSize: 12 }}>可随时跳过，不影响正常使用</Text>
        </Space>
        <Button size="small" type="text" onClick={onSkip} aria-label="跳过使用引导">
          跳过
        </Button>
      </div>

      <Title id="first-run-guide-title" level={5} style={{ margin: "8px 0 6px" }}>
        {item.title}
      </Title>
      <Text id="first-run-guide-goal" style={{ display: "block", marginBottom: 8 }}>
        {item.goal}
      </Text>

      <div className="first-run-guide-page">
        <Text type="secondary" style={{ fontSize: 12 }}>这一步请看</Text>
        <div>
          <Text strong>{item.pageName}</Text>
          {onTargetPage ? (
            <Tag color="success" style={{ marginInlineStart: 8 }}>你已在这一页</Tag>
          ) : (
            <Tag style={{ marginInlineStart: 8 }}>还没到这一页</Tag>
          )}
        </div>
      </div>

      <Text type="secondary" style={{ display: "block", margin: "10px 0 4px", fontSize: 12 }}>
        这一步要得到的信息
      </Text>
      <ul className="first-run-guide-list">
        {item.lookFor.map((line) => (
          <li key={line}>{line}</li>
        ))}
      </ul>
      <Text type="secondary" style={{ display: "block", fontSize: 12 }}>{item.note}</Text>

      <div className="first-run-guide-actions">
        <Button onClick={() => onNavigate(item.page)} type={onTargetPage ? "default" : "primary"}>
          {onTargetPage ? `再看一遍「${item.pageName}」` : `去「${item.pageName}」`}
        </Button>
        <Space size={8}>
          <Button disabled={index === 0} onClick={() => onStepChange(index - 1)}>上一步</Button>
          {last ? (
            <Button type="primary" onClick={onFinish}>完成引导</Button>
          ) : (
            <Button type="primary" onClick={() => onStepChange(index + 1)}>下一步</Button>
          )}
        </Space>
      </div>
    </aside>
  );
}
