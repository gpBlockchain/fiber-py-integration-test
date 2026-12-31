//! Black-box client-side SDK driver for Hosted LSP integration tests.
//!
//! Uses only public Fiber RPC, CKB RPC, and fiber-lsp-sdk / fiber-lsp-sdk-agent
//! interfaces. Never reads FNN RocksDB or internal node state.

use anyhow::{anyhow, ensure, Context, Result};
use ckb_types::{
    core::{ScriptHashType, TransactionBuilder},
    packed::{Bytes, CellDep, CellInput, CellOutput, OutPoint, OutPointVec, Script, Transaction},
    prelude::*,
};
use clap::Parser;
use fiber_lsp_sdk::{
    ChainVerifier, ChannelSigningContent, CloseAuthorization, Musig2SignableContent,
    OpeningNetwork, PaymentAuthorization, SignerError, VerifiedCell,
};
use fiber_lsp_sdk_agent::{
    Agent, AgentConfig, DevChain, EventStream, FiberRpc, FileSignerStore, HttpFiberRpc,
};
use fiber_types::Hash256;
use serde::Deserialize;
use serde_json::{json, Value};
use std::{
    fs,
    io::Write,
    path::{Path, PathBuf},
    time::Duration,
};
use tokio::{
    io::{AsyncBufReadExt, AsyncWriteExt, BufReader},
    net::TcpListener,
};

fn parse_pubkey(value: &str) -> Result<fiber_types::Pubkey> {
    let bytes = hex::decode(value.trim_start_matches("0x")).context("decode public key")?;
    fiber_types::Pubkey::from_slice(&bytes).context("parse public key")
}

#[derive(Parser)]
struct Args {
    #[arg(long)]
    rpc: String,
    /// Dedicated WebSocket RPC URL for signing subscriptions.
    #[arg(long)]
    ws_rpc: String,
    #[arg(long)]
    store: PathBuf,
    #[arg(long)]
    status_file: PathBuf,
    #[arg(long)]
    control_addr: String,
    #[arg(long)]
    operator_token: String,
    /// Keep WS connection open when the HTTP proxy deliberately holds a saved signature.
    #[arg(long)]
    ack_held_events: bool,
}

#[derive(Deserialize)]
#[serde(rename_all = "kebab-case")]
enum MissingPermission {
    SubscriptionsWrite,
    ChannelSigningRead,
    None,
}

#[derive(Deserialize)]
struct SubscriptionToken {
    token: String,
    private_key_file: PathBuf,
    missing_permission: MissingPermission,
}

fn subscription_token() -> Result<()> {
    use biscuit_auth::{
        builder::{Fact, Term},
        AuthorizerBuilder, Biscuit, KeyPair, PrivateKey,
    };
    use std::str::FromStr;

    let input: SubscriptionToken = serde_json::from_reader(std::io::stdin())?;
    let private_key = fs::read_to_string(input.private_key_file)?;
    let root = KeyPair::from(&PrivateKey::from_str(private_key.trim())?);
    let original = Biscuit::from_base64(&input.token, root.public())?;
    let mut authorizer = AuthorizerBuilder::new().build(&original)?;
    let tenants: Vec<(String,)> = authorizer.query("data($id) <- tenant($id)")?;
    let nodes: Vec<(String,)> = authorizer.query("data($id) <- node($id)")?;
    ensure!(
        tenants.len() == 1 && nodes.len() == 1,
        "expected tenant token"
    );
    let builder = Biscuit::builder()
        .fact(Fact::new(
            "tenant".into(),
            &[Term::Str(tenants[0].0.clone())],
        ))?
        .fact(Fact::new("node".into(), &[Term::Str(nodes[0].0.clone())]))?;
    if matches!(input.missing_permission, MissingPermission::None) {
        let builder = builder
            .fact("read(\"channels\")")?
            .fact("write(\"subscriptions\")")?;
        for length in 1..=3 {
            let token = builder
                .clone()
                .fact(Fact::new(
                    "lsp_test_encoding_pad".into(),
                    &[Term::Str("x".repeat(length))],
                ))?
                .build(&root)?
                .to_base64()?;
            if token.ends_with('=') {
                println!("{}", json!({"token": token}));
                return Ok(());
            }
        }
        anyhow::bail!("could not produce a valid padded browser test credential");
    }
    let builder = match input.missing_permission {
        MissingPermission::SubscriptionsWrite => builder.fact("read(\"channels\")")?,
        MissingPermission::ChannelSigningRead => builder.fact("write(\"subscriptions\")")?,
        MissingPermission::None => unreachable!(),
    };
    println!("{}", json!({"token": builder.build(&root)?.to_base64()?}));
    Ok(())
}

fn operator_subscription_token() -> Result<()> {
    use biscuit_auth::{Biscuit, KeyPair, PrivateKey};
    use std::str::FromStr;

    #[derive(Deserialize)]
    struct Input {
        private_key_file: PathBuf,
    }
    let input: Input = serde_json::from_reader(std::io::stdin())?;
    let private_key = fs::read_to_string(input.private_key_file)?;
    let root = KeyPair::from(&PrivateKey::from_str(private_key.trim())?);
    let token = Biscuit::builder()
        .fact("write(\"subscriptions\")")?
        .fact("read(\"channels\")")?
        .build(&root)?
        .to_base64()?;
    println!("{}", json!({"token": token}));
    Ok(())
}

fn transaction_size(lock: Script, close: Option<Script>, dep_count: usize) -> u64 {
    let mut builder = TransactionBuilder::default()
        .cell_deps(vec![CellDep::default(); dep_count].pack())
        .input(CellInput::default())
        .output(CellOutput::new_builder().lock(lock).build())
        .output_data(Bytes::default())
        .witness(vec![0u8; 16 + 32 + 64].pack());
    if let Some(lock) = close {
        builder = builder
            .output(CellOutput::new_builder().lock(lock).build())
            .output_data(Bytes::default());
    }
    builder.build().data().serialized_size_in_block() as u64
}

fn close_fee() -> Result<()> {
    #[derive(Deserialize)]
    struct Input {
        local_shutdown_script: ckb_jsonrpc_types::Script,
        remote_shutdown_script: ckb_jsonrpc_types::Script,
        funding_dep_count: usize,
    }
    let input: Input = serde_json::from_reader(std::io::stdin())?;
    let fee = transaction_size(
        input.local_shutdown_script.into(),
        Some(input.remote_shutdown_script.into()),
        input.funding_dep_count,
    );
    println!("{}", json!({"close_fee": fee}));
    Ok(())
}

#[derive(Clone, Deserialize)]
struct DeployedChainConfig {
    url: String,
    scripts: Value,
    contracts: PathBuf,
    audit: PathBuf,
}

#[derive(Clone)]
struct DeployedChain {
    config: DeployedChainConfig,
    delegate: DevChain,
    client: reqwest::Client,
    funding_deps: Vec<CellDep>,
    settlement_deps: Vec<CellDep>,
}

impl DeployedChain {
    async fn new(config: DeployedChainConfig) -> Result<Self> {
        let mut chain = Self {
            delegate: DevChain::new(&config.url)?,
            config,
            client: reqwest::Client::builder()
                .no_proxy()
                .timeout(Duration::from_secs(10))
                .build()?,
            funding_deps: vec![],
            settlement_deps: vec![],
        };
        let funding = chain.contract("FundingLock", "funding-lock").await?;
        let commitment = chain.contract("CommitmentLock", "commitment-lock").await?;
        let auth: CellDep = serde_json::from_value::<ckb_jsonrpc_types::CellDep>(
            chain.config.scripts["FundingLock"]["cell_deps"][1]["cell_dep"].clone(),
        )?
        .into();
        ensure!(
            chain.config.scripts["FundingLock"]["cell_deps"][1]
                == chain.config.scripts["CommitmentLock"]["cell_deps"][1],
            "different auth deps"
        );
        chain.check_binary(&auth.out_point(), "auth").await?;
        let genesis = chain.call("get_block_by_number", json!(["0x0"])).await?;
        let cells: ckb_jsonrpc_types::TransactionView =
            serde_json::from_value(genesis["transactions"][0].clone())?;
        let groups: ckb_jsonrpc_types::TransactionView =
            serde_json::from_value(genesis["transactions"][1].clone())?;
        let group = OutPoint::new(groups.hash.pack(), 0);
        let live = chain.live_cell(&group).await?;
        let members = OutPointVec::from_slice(&live.data)?;
        ensure!(
            members.into_iter().collect::<Vec<_>>()
                == vec![
                    OutPoint::new(cells.hash.pack(), 3),
                    OutPoint::new(cells.hash.pack(), 1),
                ],
            "unexpected sighash group members"
        );
        chain.funding_deps = vec![funding, auth.clone()];
        chain.settlement_deps = vec![
            commitment,
            auth,
            CellDep::new_builder()
                .out_point(group)
                .dep_type(1u8)
                .build(),
        ];
        Ok(chain)
    }

    fn evidence(&self, value: Value) -> Result<()> {
        writeln!(
            fs::OpenOptions::new()
                .create(true)
                .append(true)
                .open(&self.config.audit)?,
            "{value}"
        )?;
        Ok(())
    }

    async fn call(&self, method: &str, params: Value) -> Result<Value> {
        let reply: Value = self
            .client
            .post(&self.config.url)
            .json(&json!({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}))
            .send()
            .await?
            .error_for_status()?
            .json()
            .await?;
        ensure!(
            reply.get("error").is_none(),
            "CKB {method}: {}",
            reply["error"]
        );
        Ok(reply["result"].clone())
    }

    async fn check_binary(&self, outpoint: &OutPoint, name: &str) -> Result<()> {
        let cell = self.live_cell(outpoint).await?;
        let expected = fs::read(self.config.contracts.join(name))?;
        ensure!(cell.data == expected, "deployed contract bytes differ: {name}");
        Ok(())
    }

    async fn contract(&self, script_name: &str, binary_name: &str) -> Result<CellDep> {
        let script_val = &self.config.scripts[script_name];
        let script: Script =
            serde_json::from_value::<ckb_jsonrpc_types::Script>(script_val["script"].clone())?
                .into();
        let dep_entry = &script_val["cell_deps"][0];
        let outpoint: OutPoint = if let Some(type_id) = dep_entry.get("type_id") {
            let cells = self
                .call(
                    "get_cells",
                    json!([
                        {"script": type_id, "script_type": "type", "script_search_mode": "exact"},
                        "asc",
                        "0x2"
                    ]),
                )
                .await?;
            let objects = cells["objects"]
                .as_array()
                .context("missing get_cells objects")?;
            ensure!(objects.len() == 1, "expected unique Type ID cell for {script_name}");
            serde_json::from_value::<ckb_jsonrpc_types::OutPoint>(objects[0]["out_point"].clone())?
                .into()
        } else {
            let dep: CellDep = serde_json::from_value::<ckb_jsonrpc_types::CellDep>(
                dep_entry["cell_dep"].clone(),
            )?
            .into();
            dep.out_point()
        };
        let cell = self.live_cell(&outpoint).await?;
        let expected = fs::read(self.config.contracts.join(binary_name))?;
        ensure!(
            cell.data == expected,
            "deployed contract bytes differ: {binary_name}"
        );
        let code_hash = match ScriptHashType::try_from(script.hash_type())? {
            ScriptHashType::Type => cell
                .output
                .type_()
                .to_opt()
                .context("missing contract Type ID")?
                .calc_script_hash(),
            ScriptHashType::Data2 => CellOutput::calc_data_hash(&cell.data),
            _ => anyhow::bail!("unexpected hash type for {script_name}"),
        };
        ensure!(
            script.code_hash() == code_hash,
            "deployed code hash mismatch for {script_name}"
        );
        Ok(CellDep::new_builder()
            .out_point(outpoint)
            .dep_type(0u8)
            .build())
    }
}

#[async_trait::async_trait]
impl ChainVerifier for DeployedChain {
    async fn live_cell(&self, outpoint: &OutPoint) -> Result<VerifiedCell, SignerError> {
        self.delegate.live_cell(outpoint).await
    }

    async fn verify_commitment_lineage(
        &self,
        source: Hash256,
        outpoint: &OutPoint,
    ) -> Result<(), SignerError> {
        self.delegate
            .verify_commitment_lineage(source, outpoint)
            .await
    }

    async fn verify_maturity(&self, inputs: &[CellInput]) -> Result<(), SignerError> {
        self.delegate.verify_maturity(inputs).await
    }

    async fn median_time_ms(&self) -> Result<u64, SignerError> {
        self.delegate.median_time_ms().await
    }
}

#[derive(Deserialize)]
struct Open {
    params: fiber_json_types::OpenChannelWithExternalFundingParams,
    funding_lock: ckb_jsonrpc_types::Script,
    commitment_lock: ckb_jsonrpc_types::Script,
    commitment_cell_deps: usize,
    ckb_rpc_url: String,
    epoch_duration_ms: Option<u64>,
}

async fn control(
    agent: &mut Agent<HttpFiberRpc, FileSignerStore>,
    rpc: &HttpFiberRpc,
    chain: &mut Option<DeployedChain>,
    value: Value,
) -> Result<Value> {
    let operation = value["operation"].as_str().context("operation")?;
    if operation == "open" {
        let open: Open = serde_json::from_value(value)?;
        let network = OpeningNetwork {
            funding_lock: open.funding_lock.into(),
            commitment_lock: open.commitment_lock.into(),
            commitment_cell_deps: open.commitment_cell_deps,
            epoch_duration_ms: open.epoch_duration_ms.unwrap_or(2000),
            minimum_shutdown_fee: 100_000_000,
        };
        let opened = agent
            .open_tenant_channel(open.params, &network, &open.ckb_rpc_url)
            .await?;
        return Ok(serde_json::to_value(opened)?);
    }
    if operation == "preimage-configure-deployed" {
        *chain = Some(
            DeployedChain::new(serde_json::from_value(value["config"].clone())?).await?,
        );
        let configured = chain.as_ref().unwrap();
        return Ok(json!({
            "configured": true,
            "funding_deps": configured.funding_deps.iter().cloned().map(ckb_jsonrpc_types::CellDep::from).collect::<Vec<_>>(),
            "settlement_deps": configured.settlement_deps.iter().cloned().map(ckb_jsonrpc_types::CellDep::from).collect::<Vec<_>>(),
        }));
    }
    if operation == "preimage-configure" {
        let url = value["ckb_rpc_url"]
            .as_str()
            .context("independent CKB URL")?;
        let contracts = value["contracts_dir"]
            .as_str()
            .context("trusted contract directory")?;
        agent.configure_chain(url, Path::new(contracts)).await?;
        return Ok(json!({"configured": true}));
    }
    let channel: Hash256 = value["channel_id"]
        .as_str()
        .context("channel id")?
        .parse()?;
    if operation == "wait-opening-commitment" {
        agent.wait_for_opening_commitment(channel).await?;
        return Ok(json!({"verified": true}));
    }
    if operation == "release-preimage" {
        let payment_hash: Hash256 = value["payment_hash"]
            .as_str()
            .context("payment hash")?
            .parse()?;
        let preimage: Hash256 = value["preimage"].as_str().context("preimage")?.parse()?;
        agent
            .authorize(fiber_lsp_sdk_agent::FixtureAuthorization::ReleasePreimage {
                channel_id: channel,
                payment_hash,
                preimage,
                target: fiber_lsp_sdk_agent::PreimageTarget::Invoice,
            })
            .await?;
        return Ok(json!({"released": true}));
    }
    if operation == "release-preimage-deployed" {
        let chain = chain.as_ref().context("deployed chain not configured")?;
        let payment_hash: Hash256 = value["payment_hash"]
            .as_str()
            .context("payment hash")?
            .parse()?;
        let preimage: Hash256 = value["preimage"].as_str().context("preimage")?.parse()?;
        let signer = agent
            .open_channel(agent.binding(channel).context("unbound channel")?)
            .await?;
        let token = agent.tenant_token()?;
        let now_ms: u64 = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)?
            .as_millis()
            .try_into()?;
        let reference = signer
            .authorize_preimage_release(payment_hash, preimage, now_ms, chain)
            .await?;
        chain.evidence(json!({
            "stage": "preimage_authorized",
            "payment_hash": payment_hash,
            "reference": format!("{reference:?}"),
        }))?;
        rpc.settle_invoice(
            &token,
            fiber_json_types::SettleInvoiceParams {
                payment_hash: payment_hash.into(),
                payment_preimage: preimage.into(),
            },
        )
        .await?;
        chain.evidence(json!({
            "stage": "invoice_settled",
            "payment_hash": payment_hash,
        }))?;
        return Ok(json!({"released": true}));
    }
    let signer = agent
        .open_channel(agent.binding(channel).context("unbound channel")?)
        .await?;
    if operation == "outgoing-payment" {
        let terms: PaymentAuthorization =
            serde_json::from_value(value["authorization"].clone())?;
        signer.authorize_payment(terms).await?;
        return Ok(json!({"saved": true}));
    }
    match operation {
        "cancel" => {
            let hash: Hash256 = value["payment_hash"].as_str().context("hash")?.parse()?;
            signer.authorize_cancellation(hash).await?;
        }
        "invoice" => {
            let terms: PaymentAuthorization =
                serde_json::from_value(value["authorization"].clone())?;
            let preimage: Hash256 = value["preimage"].as_str().context("preimage")?.parse()?;
            signer.authorize_invoice(terms, preimage).await?;
        }
        "fulfill" => {
            let hash: Hash256 = value["payment_hash"].as_str().context("hash")?.parse()?;
            let preimage: Hash256 = value["preimage"].as_str().context("preimage")?.parse()?;
            ensure!(
                signer
                    .recovery_records()
                    .await?
                    .iter()
                    .any(|r| r.settlement.data.tlcs.iter().any(|t| t.payment_hash == hash)),
                "TLC must be verified before fulfillment"
            );
            signer.authorize_fulfillment(hash, preimage).await?;
        }
        "close" => {
            let fee = value["fee"].as_u64().context("fee")?;
            signer
                .authorize_close(CloseAuthorization {
                    fee,
                    local_fee_share: 0,
                    remote_fee_share: fee,
                })
                .await?;
        }
        "records" => {
            return Ok(json!(signer
                .recovery_records()
                .await?
                .iter()
                .map(|r| json!({
                    "version": r.reference.version,
                    "for_remote": r.reference.for_remote,
                    "complete": r.complete_signature.is_some(),
                    "nonce_slot": r.content.nonce_slot(),
                    "commitment_counter": r.content.commitment_counter(),
                    "signing_message": format!("{:#x}", Hash256::from(r.content.signing_message())),
                    "transaction_hash": match &r.content {
                        ChannelSigningContent::Musig2(content) => match &content.content {
                            Musig2SignableContent::CommitmentTransaction(tx) => {
                                Some(format!("{:#x}", tx.clone().into_view().hash()))
                            }
                            _ => None,
                        },
                        _ => None,
                    },
                    "tlcs": r
                        .settlement
                        .data
                        .tlcs
                        .iter()
                        .map(|t| json!({
                            "payment_hash": format!("{:#x}", t.payment_hash),
                            "expiry": t.expiry,
                        }))
                        .collect::<Vec<_>>(),
                }))
                .collect::<Vec<_>>()));
        }
        _ => return Err(anyhow!("unknown control operation: {operation}")),
    }
    Ok(json!({"saved": true}))
}

#[tokio::main]
async fn main() -> Result<()> {
    match std::env::args().nth(1).as_deref() {
        Some("subscription-token") => return subscription_token(),
        Some("operator-subscription-token") => return operator_subscription_token(),
        Some("close-fee") => return close_fee(),
        Some("commitment-message") => {
            let transaction: ckb_jsonrpc_types::Transaction =
                serde_json::from_reader(std::io::stdin())?;
            let transaction: Transaction = transaction.into();
            println!(
                "{:#x}",
                Hash256::from(fiber_types::compute_tx_message(&transaction))
            );
            return Ok(());
        }
        _ => {}
    }

    let args = Args::parse();
    let mut chain = None;
    let rpc = HttpFiberRpc::new(&args.rpc, args.operator_token)?;
    let mut agent = Agent::open(
        rpc.clone(),
        AgentConfig {
            store_dir: args.store,
            status_file: Some(args.status_file),
            lsp_node_id: parse_pubkey(
                &std::env::var("LSP_NODE_ID")
                    .context("LSP_NODE_ID must identify the hosted LSP")?,
            )?,
        },
    )
    .await?;
    agent.initialize().await?;
    let mut events = EventStream::connect(&args.ws_rpc, agent.tenant_token()?)?;
    let listener = TcpListener::bind(&args.control_addr).await?;
    loop {
        tokio::select! {
            accepted = listener.accept() => {
                let (stream, _) = accepted?;
                let mut stream = BufReader::new(stream);
                let mut line = String::new();
                stream.read_line(&mut line).await?;
                let response = match serde_json::from_str::<Value>(&line) {
                    Ok(value) => match control(&mut agent, &rpc, &mut chain, value).await {
                        Ok(result) => json!({"result": result}),
                        Err(error) => json!({"error": format!("{error:#}")}),
                    },
                    Err(error) => json!({"error": error.to_string()}),
                };
                stream.get_mut().write_all(format!("{response}\n").as_bytes()).await?;
            }
            delivery = events.next() => {
                let delivery = delivery.context("tenant event reader stopped")?;
                let result = agent.handle_event(delivery.event).await;
                let held_by_test = args.ack_held_events
                    && result
                        .as_ref()
                        .err()
                        .is_some_and(|error| format!("{error:#}") == "test driver pauses this submission");
                let _ = delivery.processed.send(result.is_ok() || held_by_test);
                if held_by_test {
                    eprintln!("event: saved signature held by test; subscription stays connected");
                } else if let Err(error) = result {
                    eprintln!("event: {error:#}");
                }
            }
        }
    }
}
