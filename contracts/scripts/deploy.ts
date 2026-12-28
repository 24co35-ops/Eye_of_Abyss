import { ethers, network } from "hardhat";

async function main() {
  const [deployer] = await ethers.getSigners();
  console.log(`Deploying EvidenceRegistry to network: ${network.name}`);
  console.log(`Deployer address: ${deployer ? deployer.address : "unknown"}`);

  const EvidenceRegistry = await ethers.getContractFactory("EvidenceRegistry");
  const registry = await EvidenceRegistry.deploy();
  await registry.waitForDeployment();

  const contractAddress = await registry.getAddress();

  const relayer = (process.env.RELAYER_ADDRESS || "").trim();
  if (relayer) {
    if (!ethers.isAddress(relayer)) {
      throw new Error(`Invalid RELAYER_ADDRESS: ${relayer}`);
    }
    const tx = await registry.setRelayer(relayer, true);
    await tx.wait();
    const isAuth = await registry.authorizedRelayers(relayer);
    if (!isAuth) {
      throw new Error(`Failed to authorize relayer ${relayer}`);
    }
    console.log(`Authorized relayer: ${relayer}`);
  }

  // Sanity check read path via verify() on zero bytes32
  const [isAnchored, ts] = await registry.verify(ethers.ZeroHash);
  if (isAnchored !== false || ts !== 0n) {
    throw new Error(`Unexpected verify(ZeroHash) result: anchored=${isAnchored}, ts=${ts}`);
  }

  console.log(`EVIDENCE_REGISTRY_ADDRESS=${contractAddress}`);
  console.log(`Network=${network.name} verify(ZeroHash)=(false, 0)`);
}

main().catch((e) => {
  console.error("Deployment failed:", e);
  process.exitCode = 1;
});
