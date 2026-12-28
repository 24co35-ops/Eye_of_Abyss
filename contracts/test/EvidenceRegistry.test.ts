import { expect } from "chai";
import { ethers } from "hardhat";

describe("EvidenceRegistry", function () {
  it("deploys, anchors, verifies, and reverts on double-anchor", async function () {
    const EvidenceRegistry = await ethers.getContractFactory("EvidenceRegistry");
    const registry = await EvidenceRegistry.deploy();
    await registry.waitForDeployment();

    const evidenceHash = ethers.keccak256(ethers.toUtf8Bytes("canonical-evidence-v1"));
    const caseId = "00000000-0000-0000-0000-000000000001";
    const moduleId = "chaineye";
    const ipfsCid = "bafybeigdyrzt5sfp7udm7hu76uh7y26nf3efuylqabf3oclgtqy55fbzdi";

    const [beforeAnchored, beforeTs] = await registry.verify(evidenceHash);
    expect(beforeAnchored).to.equal(false);
    expect(beforeTs).to.equal(0n);

    await expect(registry.anchor(evidenceHash, caseId, moduleId, ipfsCid))
      .to.emit(registry, "EvidenceAnchored");

    const [isAnchored, ts] = await registry.verify(evidenceHash);
    expect(isAnchored).to.equal(true);
    expect(ts).to.be.greaterThan(0n);

    await expect(
      registry.anchor(evidenceHash, caseId, moduleId, ipfsCid)
    ).to.be.revertedWith("Already anchored");

    const [, relayer] = await ethers.getSigners();
    await registry.setRelayer(relayer.address, true);
    expect(await registry.authorizedRelayers(relayer.address)).to.equal(true);
    const secondHash = ethers.keccak256(ethers.toUtf8Bytes("canonical-evidence-v1-relayer"));
    await expect(
      registry.connect(relayer).anchor(secondHash, caseId, moduleId, ipfsCid)
    ).to.emit(registry, "EvidenceAnchored");
  });
});

