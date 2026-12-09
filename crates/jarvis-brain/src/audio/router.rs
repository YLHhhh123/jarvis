//! 多后端调度：[`SttRouter`]。
//!
//! # 为什么需要它
//!
//! 真实部署里「语音转写」几乎从不是一条路：本机可能装着 whisper.cpp，
//! 局域网有 newapi 的 paraformer 渠道，两边的可用性完全独立（本地模型没加载、
//! 上游渠道被禁、网关临时 500…）。用户发语音时**不该**因为其中一条路挂了就彻底失聪。
//!
//! 所以这里做一件很朴素的事：按配置顺序试，第一个成功的胜出。
//!
//! ```text
//! local（失败：可执行文件不在）
//!   └─ warn! ─→ openai（成功）  → 用它
//! ```
//!
//! # 三条规则（都是踩过坑才写下来的）
//!
//! 1. **不可用的后端直接跳过，不算失败**。`is_available() == false` 表示
//!    「配置层面就知道用不了」（本地模型没配）。为它打一条 `warn!` 会把日志刷满，
//!    而且会误导运维去查一个本来就没打算用的后端。
//! 2. **失败要在日志里留痕，且带后端名**。语音链路的问题定位成本很高
//!    （用户只说「它听不懂我说话」），日志里必须能看出「谁试了、为什么不行」。
//! 3. **全失败返回最后一个错误**。最近一次失败通常最有诊断价值：
//!    前一个可能是「本地没装」，最后一个是「上游 500」——后者才是要修的。
//!
//! # 不做什么
//!
//! - 不重试同一个后端（重试策略属于后端自己，`AudioError::is_retryable` 已给出判据）。
//! - 不合并多个后端的结果（投票/拼接在短句上只会制造幻觉）。
//! - 不缓存（一句话只说一次，缓存只会让「重说一遍」拿到旧结果）。

use std::sync::Arc;

use tracing::{debug, warn};

use crate::audio::backend::{SttBackend, SttRequest, SttResponse};
use crate::audio::types::AudioError;

/// 多后端调度器。
///
/// 内部只存 `Vec<Arc<dyn SttBackend>>`：顺序即优先级，构造时确定、运行期不变。
/// 不做热替换 —— 换后端应该走重启（配置变了本来就该重启），
/// 运行期改序列会让「这次为什么用了备选」变成无法复现的问题。
#[derive(Clone)]
pub struct SttRouter {
    backends: Vec<Arc<dyn SttBackend>>,
}

impl std::fmt::Debug for SttRouter {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("SttRouter")
            .field(
                "backends",
                &self.backends.iter().map(|b| b.name()).collect::<Vec<_>>(),
            )
            .finish()
    }
}

impl SttRouter {
    /// 按优先级构造。空列表合法 —— 它表示「STT 关闭」，
    /// 由 [`SttRouter::has_available`] 与调用方决定要不要挂能力。
    pub fn new(backends: Vec<Arc<dyn SttBackend>>) -> Self {
        Self { backends }
    }

    /// 后端名列表（按优先级）。doctor 与启动日志用。
    pub fn backend_names(&self) -> Vec<&str> {
        self.backends.iter().map(|b| b.name()).collect()
    }

    /// 后端数量。
    pub fn len(&self) -> usize {
        self.backends.len()
    }

    /// 是否一个后端都没配。
    pub fn is_empty(&self) -> bool {
        self.backends.is_empty()
    }

    /// 有没有**当前**可用的后端。
    ///
    /// 注意它只反映静态可判定性（配置完整、可执行文件在），
    /// 不代表上游此刻真的活着 —— 那只能靠实际转写验证。
    pub fn has_available(&self) -> bool {
        self.backends.iter().any(|b| b.is_available())
    }

    /// 按顺序尝试，第一个成功的返回。
    ///
    /// 全部失败 → 返回**最后一个**错误。
    pub async fn transcribe(&self, req: SttRequest) -> Result<SttResponse, AudioError> {
        if self.backends.is_empty() {
            return Err(AudioError::NotConfigured(
                "未配置任何语音转文字后端（[audio.stt] backends 为空）".to_string(),
            ));
        }

        let mut last_err: Option<AudioError> = None;
        let mut tried = 0usize;

        for backend in &self.backends {
            let name = backend.name();
            if !backend.is_available() {
                // 规则 1：不可用 ≠ 失败。debug 级别留一行，不刷 warn。
                debug!(backend = %name, "后端当前不可用，跳过");
                continue;
            }
            tried += 1;
            match backend.transcribe(req.clone()).await {
                Ok(resp) => {
                    if tried > 1 {
                        // 走到这里说明前面有后端失败了 —— 这是降级成功，
                        // 必须留下足够显眼的痕迹，否则「为什么这次慢/字不对」无从解释。
                        warn!(
                            backend = %name,
                            skipped_or_failed = tried - 1,
                            "语音后端降级成功"
                        );
                    } else {
                        debug!(backend = %name, "语音转写成功");
                    }
                    return Ok(resp);
                }
                Err(e) => {
                    warn!(
                        backend = %name,
                        error = %e,
                        retryable = e.is_retryable(),
                        "语音后端失败，尝试下一个"
                    );
                    last_err = Some(e);
                }
            }
        }

        match last_err {
            // 有后端但全都 `is_available() == false`：这不是「都失败了」，
            // 而是一个都没试。如实报告，别拿一个编造的错误糊弄。
            None => Err(AudioError::NotConfigured(
                "所有语音转文字后端当前不可用（is_available 全为 false）".to_string(),
            )),
            Some(e) => Err(e),
        }
    }
}

// ---------------------------------------------------------------------------
// 当作单个 AudioBackend 使用
// ---------------------------------------------------------------------------

/// # 为什么让路由本身也实现 `AudioBackend`
///
/// 插件注册表里 `PluginInstance::Audio` 装的是 **单个** `Arc<dyn AudioBackend>`。
/// 而真实部署的「语音能力」是一个**路由**（多个后端按优先级降级）。
///
/// 两种做法：
///
/// 1. 让注册表能装多个 Audio 实例，装配方自己去挑 —— 那等于把降级逻辑
///    搬到装配方，而装配方本来就不该知道「谁先谁后」这种运行期策略。
/// 2. 让路由自身满足 `AudioBackend` —— 从注册表的视角看，它就是
///    「一个能转写的后端」，降级是它的内部事务。
///
/// 选 2。这条实现的代价约 20 行，换来的是「语音也是一个插件」，
/// 与 recall / tools / llm 的装配形态一致 —— 装配方只需要 `first_of(Audio)`
/// 然后取回来用，不必区分「这是单个后端还是路由」。
#[async_trait::async_trait]
impl crate::plugin::AudioBackend for SttRouter {
    async fn transcribe(
        &self,
        req: SttRequest,
    ) -> std::result::Result<SttResponse, crate::audio::AudioError> {
        // 直接转给上面的降级实现 —— 不重复写一遍「试、失败、再试」。
        self.transcribe(req).await
    }

    fn name(&self) -> &str {
        "stt-router"
    }

    fn has_stt(&self) -> bool {
        self.has_available()
    }

    fn model(&self) -> Option<&str> {
        // 路由没有单一模型名 —— 每个后端各有一个。返回 `None` 比返回
        // 第一个后端的名更诚实：doctor 那边会显示「stt-router」，
        // 具体后端要靠 `backend_names()` 看。
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::audio::backend::{MockSttBackend, SttResponse};

    fn req() -> SttRequest {
        SttRequest::new(b"RIFF....WAVEfake".to_vec(), "a.wav")
    }

    #[tokio::test]
    async fn single_backend_success() {
        let router = SttRouter::new(vec![Arc::new(MockSttBackend::new("你好"))]);
        let r = router.transcribe(req()).await.expect("应成功");
        assert_eq!(r.text, "你好");
        assert_eq!(r.backend, "mock");
        assert!(router.has_available());
    }

    #[tokio::test]
    async fn first_failure_falls_back_to_second() {
        // 核心用例：本地挂了 → 走 openai
        let local = Arc::new(
            MockSttBackend::failing(AudioError::LocalFailed {
                command: "/missing/whisper".into(),
                detail: "可执行文件无法启动".into(),
            })
            .with_name("local"),
        );
        let remote = Arc::new(MockSttBackend::new("转写结果").with_name("openai"));
        let router = SttRouter::new(vec![local.clone(), remote.clone()]);

        let r = router.transcribe(req()).await.expect("第二个应接手");
        assert_eq!(r.text, "转写结果");
        assert_eq!(r.backend, "openai", "必须记录真实出力后端");
        assert_eq!(local.calls(), 1, "第一个应被尝试过");
        assert_eq!(remote.calls(), 1);
    }

    #[tokio::test]
    async fn unavailable_backend_is_skipped_without_being_called() {
        let dead = Arc::new(MockSttBackend::unavailable().with_name("local"));
        let alive = Arc::new(MockSttBackend::new("ok").with_name("openai"));
        let router = SttRouter::new(vec![dead.clone(), alive.clone()]);

        let r = router.transcribe(req()).await.expect("应走第二个");
        assert_eq!(r.backend, "openai");
        assert_eq!(dead.calls(), 0, "不可用的后端不该被调用");
        assert_eq!(alive.calls(), 1);
    }

    #[tokio::test]
    async fn all_failed_returns_last_error() {
        let a = Arc::new(
            MockSttBackend::failing(AudioError::EmptyResult).with_name("local"),
        );
        let b = Arc::new(
            MockSttBackend::failing(AudioError::Upstream {
                status: 503,
                body: "bridge down".into(),
            })
            .with_name("openai"),
        );
        let router = SttRouter::new(vec![a, b]);

        let e = router.transcribe(req()).await.expect_err("应报错");
        match e {
            AudioError::Upstream { status, body } => {
                assert_eq!(status, 503, "应为最后一个错误");
                assert!(body.contains("bridge down"));
            }
            other => panic!("应返回最后一个错误，实际: {other:?}"),
        }
    }

    #[tokio::test]
    async fn empty_router_reports_not_configured() {
        let router = SttRouter::new(vec![]);
        assert!(router.is_empty());
        assert!(!router.has_available());

        let e = router.transcribe(req()).await.expect_err("空列表必须报错");
        match e {
            AudioError::NotConfigured(m) => assert!(m.contains("未配置"), "{m}"),
            other => panic!("类型不对: {other:?}"),
        }
    }

    #[tokio::test]
    async fn all_unavailable_reports_distinct_error() {
        // 全都 is_available=false → 一个都没试，报错文案要与「全失败」可区分
        let router = SttRouter::new(vec![
            Arc::new(MockSttBackend::unavailable().with_name("local")),
            Arc::new(MockSttBackend::unavailable().with_name("openai")),
        ]);
        let e = router.transcribe(req()).await.expect_err("必须报错");
        match e {
            AudioError::NotConfigured(m) => assert!(m.contains("不可用"), "{m}"),
            other => panic!("类型不对: {other:?}"),
        }
    }

    #[tokio::test]
    async fn router_is_cloneable_and_keeps_order() {
        let router = SttRouter::new(vec![
            Arc::new(MockSttBackend::new("a").with_name("first")),
            Arc::new(MockSttBackend::new("b").with_name("second")),
        ]);
        assert_eq!(router.backend_names(), vec!["first", "second"]);
        assert_eq!(router.len(), 2);
        let copy = router.clone();
        let r: SttResponse = copy.transcribe(req()).await.unwrap();
        assert_eq!(r.text, "a", "顺序即优先级");
    }
}
