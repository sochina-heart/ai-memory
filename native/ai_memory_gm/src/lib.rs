//! SM3 and SM4 for unmigrated secret records. New stores use AES-GCM-SIV.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyModule;

const SM4_SBOX: [u8; 256] = [
    0xd6, 0x90, 0xe9, 0xfe, 0xcc, 0xe1, 0x3d, 0xb7, 0x16, 0xb6, 0x14, 0xc2, 0x28, 0xfb, 0x2c, 0x05,
    0x2b, 0x67, 0x9a, 0x76, 0x2a, 0xbe, 0x04, 0xc3, 0xaa, 0x44, 0x13, 0x26, 0x49, 0x86, 0x06, 0x99,
    0x9c, 0x42, 0x50, 0xf4, 0x91, 0xef, 0x98, 0x7a, 0x33, 0x54, 0x0b, 0x43, 0xed, 0xcf, 0xac, 0x62,
    0xe4, 0xb3, 0x1c, 0xa9, 0xc9, 0x08, 0xe8, 0x95, 0x80, 0xdf, 0x94, 0xfa, 0x75, 0x8f, 0x3f, 0xa6,
    0x47, 0x07, 0xa7, 0xfc, 0xf3, 0x73, 0x17, 0xba, 0x83, 0x59, 0x3c, 0x19, 0xe6, 0x85, 0x4f, 0xa8,
    0x68, 0x6b, 0x81, 0xb2, 0x71, 0x64, 0xda, 0x8b, 0xf8, 0xeb, 0x0f, 0x4b, 0x70, 0x56, 0x9d, 0x35,
    0x1e, 0x24, 0x0e, 0x5e, 0x63, 0x58, 0xd1, 0xa2, 0x25, 0x22, 0x7c, 0x3b, 0x01, 0x21, 0x78, 0x87,
    0xd4, 0x00, 0x46, 0x57, 0x9f, 0xd3, 0x27, 0x52, 0x4c, 0x36, 0x02, 0xe7, 0xa0, 0xc4, 0xc8, 0x9e,
    0xea, 0xbf, 0x8a, 0xd2, 0x40, 0xc7, 0x38, 0xb5, 0xa3, 0xf7, 0xf2, 0xce, 0xf9, 0x61, 0x15, 0xa1,
    0xe0, 0xae, 0x5d, 0xa4, 0x9b, 0x34, 0x1a, 0x55, 0xad, 0x93, 0x32, 0x30, 0xf5, 0x8c, 0xb1, 0xe3,
    0x1d, 0xf6, 0xe2, 0x2e, 0x82, 0x66, 0xca, 0x60, 0xc0, 0x29, 0x23, 0xab, 0x0d, 0x53, 0x4e, 0x6f,
    0xd5, 0xdb, 0x37, 0x45, 0xde, 0xfd, 0x8e, 0x2f, 0x03, 0xff, 0x6a, 0x72, 0x6d, 0x6c, 0x5b, 0x51,
    0x8d, 0x1b, 0xaf, 0x92, 0xbb, 0xdd, 0xbc, 0x7f, 0x11, 0xd9, 0x5c, 0x41, 0x1f, 0x10, 0x5a, 0xd8,
    0x0a, 0xc1, 0x31, 0x88, 0xa5, 0xcd, 0x7b, 0xbd, 0x2d, 0x74, 0xd0, 0x12, 0xb8, 0xe5, 0xb4, 0xb0,
    0x89, 0x69, 0x97, 0x4a, 0x0c, 0x96, 0x77, 0x7e, 0x65, 0xb9, 0xf1, 0x09, 0xc5, 0x6e, 0xc6, 0x84,
    0x18, 0xf0, 0x7d, 0xec, 0x3a, 0xdc, 0x4d, 0x20, 0x79, 0xee, 0x5f, 0x3e, 0xd7, 0xcb, 0x39, 0x48,
];

const SM4_FK: [u32; 4] = [0xA3B1_BAC6, 0x56AA_3350, 0x677D_9197, 0xB270_22DC];

const SM3_IV: [u32; 8] = [
    0x7380_166F,
    0x4914_B2B9,
    0x1724_42D7,
    0xDA8A_0600,
    0xA96F_30BC,
    0x1631_38AA,
    0xE38D_EE4D,
    0xB0FB_0E4E,
];

const ENC_LABEL: &[u8] = b"ai-memory-secrets-v1-enc\x01";
const MAC_LABEL: &[u8] = b"ai-memory-secrets-v1-mac\x01";

const fn sm4_ck() -> [u32; 32] {
    let mut ck = [0u32; 32];
    let mut index = 0;
    while index < 32 {
        let step = index as u32;
        ck[index] = (((4 * step) * 7) & 0xFF) << 24
            | (((4 * step + 1) * 7) & 0xFF) << 16
            | (((4 * step + 2) * 7) & 0xFF) << 8
            | (((4 * step + 3) * 7) & 0xFF);
        index += 1;
    }
    ck
}

const SM4_CK: [u32; 32] = sm4_ck();

fn crypto(message: &str) -> PyErr {
    PyValueError::new_err(message.to_string())
}

fn sm4_tau(word: u32) -> u32 {
    let bytes = word.to_be_bytes();
    u32::from_be_bytes([
        SM4_SBOX[bytes[0] as usize],
        SM4_SBOX[bytes[1] as usize],
        SM4_SBOX[bytes[2] as usize],
        SM4_SBOX[bytes[3] as usize],
    ])
}

fn sm4_l(word: u32) -> u32 {
    word ^ word.rotate_left(2) ^ word.rotate_left(10) ^ word.rotate_left(18) ^ word.rotate_left(24)
}

fn sm4_lp(word: u32) -> u32 {
    word ^ word.rotate_left(13) ^ word.rotate_left(23)
}

fn sm4_rounds(key: &[u8], block: &[u8], decrypt: bool) -> Result<[u8; 16], &'static str> {
    if key.len() != 16 || block.len() != 16 {
        return Err("SM4 expects 16-byte blocks");
    }
    let mut schedule = [0u32; 36];
    for index in 0..4 {
        let master = u32::from_be_bytes(key[index * 4..index * 4 + 4].try_into().unwrap());
        schedule[index] = master ^ SM4_FK[index];
    }
    let mut round_keys = [0u32; 32];
    for index in 0..32 {
        let mixed = schedule[index + 1] ^ schedule[index + 2] ^ schedule[index + 3] ^ SM4_CK[index];
        schedule[index + 4] = schedule[index] ^ sm4_lp(sm4_tau(mixed));
        round_keys[index] = schedule[index + 4];
    }
    if decrypt {
        round_keys.reverse();
    }
    let mut words = [0u32; 36];
    for index in 0..4 {
        words[index] = u32::from_be_bytes(block[index * 4..index * 4 + 4].try_into().unwrap());
    }
    for index in 0..32 {
        let mixed = words[index + 1] ^ words[index + 2] ^ words[index + 3] ^ round_keys[index];
        words[index + 4] = words[index] ^ sm4_l(sm4_tau(mixed));
    }
    let mut out = [0u8; 16];
    for index in 0..4 {
        out[index * 4..index * 4 + 4].copy_from_slice(&words[35 - index].to_be_bytes());
    }
    Ok(out)
}

fn pkcs7_pad(data: &[u8]) -> Vec<u8> {
    let pad = 16 - (data.len() % 16);
    let mut padded = Vec::with_capacity(data.len() + pad);
    padded.extend_from_slice(data);
    padded.extend(std::iter::repeat_n(pad as u8, pad));
    padded
}

fn pkcs7_unpad(data: &[u8]) -> Result<Vec<u8>, &'static str> {
    if data.is_empty() || data.len() % 16 != 0 {
        return Err("ciphertext length is invalid");
    }
    let pad = data[data.len() - 1] as usize;
    if !(1..=16).contains(&pad) || data[data.len() - pad..] != *vec![pad as u8; pad] {
        return Err("ciphertext padding is invalid");
    }
    Ok(data[..data.len() - pad].to_vec())
}

fn sm4_cbc(key: &[u8], iv: &[u8], data: &[u8], decrypt: bool) -> Result<Vec<u8>, &'static str> {
    if iv.len() != 16 {
        return Err("SM4 IV must be 16 bytes");
    }
    if data.len() % 16 != 0 {
        return Err("SM4 CBC length is invalid");
    }
    let mut out = Vec::with_capacity(data.len());
    let mut previous = iv.to_vec();
    for block in data.chunks(16) {
        if decrypt {
            let opened = sm4_rounds(key, block, true)?;
            out.extend(
                opened
                    .iter()
                    .zip(previous.iter())
                    .map(|(left, right)| left ^ right),
            );
            previous = block.to_vec();
        } else {
            let mixed: Vec<u8> = block
                .iter()
                .zip(previous.iter())
                .map(|(left, right)| left ^ right)
                .collect();
            previous = sm4_rounds(key, &mixed, false)?.to_vec();
            out.extend_from_slice(&previous);
        }
    }
    Ok(out)
}

fn sm3_p0(word: u32) -> u32 {
    word ^ word.rotate_left(9) ^ word.rotate_left(17)
}

fn sm3_p1(word: u32) -> u32 {
    word ^ word.rotate_left(15) ^ word.rotate_left(23)
}

fn sm3_ff(index: usize, left: u32, mid: u32, right: u32) -> u32 {
    if index < 16 {
        left ^ mid ^ right
    } else {
        (left & mid) | (left & right) | (mid & right)
    }
}

fn sm3_gg(index: usize, left: u32, mid: u32, right: u32) -> u32 {
    if index < 16 {
        left ^ mid ^ right
    } else {
        (left & mid) | (!left & right)
    }
}

fn sm3_compress(state: [u32; 8], block: &[u8]) -> [u32; 8] {
    let mut words = [0u32; 68];
    for index in 0..16 {
        words[index] = u32::from_be_bytes(block[index * 4..index * 4 + 4].try_into().unwrap());
    }
    for index in 16..68 {
        words[index] =
            sm3_p1(words[index - 16] ^ words[index - 9] ^ words[index - 3].rotate_left(15))
                ^ words[index - 13].rotate_left(7)
                ^ words[index - 6];
    }
    let mut mixed = [0u32; 64];
    for index in 0..64 {
        mixed[index] = words[index] ^ words[index + 4];
    }
    let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut h] = state;
    for index in 0..64 {
        let constant: u32 = if index < 16 { 0x79CC_4519 } else { 0x7A87_9D8A };
        let ss1 = a
            .rotate_left(12)
            .wrapping_add(e)
            .wrapping_add(constant.rotate_left((index % 32) as u32))
            .rotate_left(7);
        let ss2 = ss1 ^ a.rotate_left(12);
        let tt1 = sm3_ff(index, a, b, c)
            .wrapping_add(d)
            .wrapping_add(ss2)
            .wrapping_add(mixed[index]);
        let tt2 = sm3_gg(index, e, f, g)
            .wrapping_add(h)
            .wrapping_add(ss1)
            .wrapping_add(words[index]);
        d = c;
        c = b.rotate_left(9);
        b = a;
        a = tt1;
        h = g;
        g = f.rotate_left(19);
        f = e;
        e = sm3_p0(tt2);
    }
    [
        state[0] ^ a,
        state[1] ^ b,
        state[2] ^ c,
        state[3] ^ d,
        state[4] ^ e,
        state[5] ^ f,
        state[6] ^ g,
        state[7] ^ h,
    ]
}

fn sm3_hash(data: &[u8]) -> Vec<u8> {
    let bit_length = (data.len() as u64).saturating_mul(8);
    let mut padded = Vec::with_capacity(data.len() + 72);
    padded.extend_from_slice(data);
    padded.push(0x80);
    let zeros = (56 + 64 - (padded.len() % 64)) % 64;
    padded.extend(std::iter::repeat_n(0u8, zeros));
    padded.extend_from_slice(&bit_length.to_be_bytes());
    let mut state = SM3_IV;
    for block in padded.chunks(64) {
        state = sm3_compress(state, block);
    }
    state.into_iter().flat_map(u32::to_be_bytes).collect()
}

fn hmac_sm3_hash(key: &[u8], data: &[u8]) -> Vec<u8> {
    let mut keyed = if key.len() > 64 {
        sm3_hash(key)
    } else {
        key.to_vec()
    };
    keyed.resize(64, 0);
    let mut inner = Vec::with_capacity(64 + data.len());
    inner.extend(keyed.iter().map(|byte| byte ^ 0x36));
    inner.extend_from_slice(data);
    let mut outer = Vec::with_capacity(64 + 32);
    outer.extend(keyed.iter().map(|byte| byte ^ 0x5C));
    outer.extend(sm3_hash(&inner));
    sm3_hash(&outer)
}

fn derive(wrapping_key: &[u8], salt: &[u8]) -> Result<(Vec<u8>, Vec<u8>), &'static str> {
    if wrapping_key.is_empty() || salt.is_empty() {
        return Err("wrapping key is missing");
    }
    let material = hmac_sm3_hash(salt, wrapping_key);
    let encrypt_key = hmac_sm3_hash(&material, ENC_LABEL)[..16].to_vec();
    let mac_key = hmac_sm3_hash(&material, MAC_LABEL);
    Ok((encrypt_key, mac_key))
}

fn mac_matches(expected: &[u8], actual: &[u8]) -> bool {
    if expected.len() != actual.len() {
        return false;
    }
    let mut diff = 0u8;
    for (left, right) in expected.iter().zip(actual.iter()) {
        diff |= left ^ right;
    }
    diff == 0
}

fn seal_record(
    wrapping_key: &[u8],
    salt: &[u8],
    plaintext: &[u8],
    aad: &[u8],
    iv: &[u8],
) -> Result<(Vec<u8>, Vec<u8>), &'static str> {
    let (encrypt_key, mac_key) = derive(wrapping_key, salt)?;
    let ciphertext = sm4_cbc(&encrypt_key, iv, &pkcs7_pad(plaintext), false)?;
    let mut covered = Vec::with_capacity(aad.len() + iv.len() + ciphertext.len());
    covered.extend_from_slice(aad);
    covered.extend_from_slice(iv);
    covered.extend_from_slice(&ciphertext);
    let mac = hmac_sm3_hash(&mac_key, &covered);
    Ok((ciphertext, mac))
}

fn open_record(
    wrapping_key: &[u8],
    salt: &[u8],
    iv: &[u8],
    ciphertext: &[u8],
    mac: &[u8],
    aad: &[u8],
) -> Result<Vec<u8>, &'static str> {
    let (encrypt_key, mac_key) = derive(wrapping_key, salt)?;
    let mut covered = Vec::with_capacity(aad.len() + iv.len() + ciphertext.len());
    covered.extend_from_slice(aad);
    covered.extend_from_slice(iv);
    covered.extend_from_slice(ciphertext);
    let expected = hmac_sm3_hash(&mac_key, &covered);
    if !mac_matches(&expected, mac) {
        return Err("record failed the SM3 check");
    }
    pkcs7_unpad(&sm4_cbc(&encrypt_key, iv, ciphertext, true)?)
}

fn value_error(result: Result<Vec<u8>, &'static str>) -> PyResult<Vec<u8>> {
    result.map_err(crypto)
}

#[pyfunction]
fn sm3(py: Python<'_>, data: Vec<u8>) -> Vec<u8> {
    py.detach(move || sm3_hash(&data))
}

#[pyfunction]
fn hmac_sm3(py: Python<'_>, key: Vec<u8>, data: Vec<u8>) -> Vec<u8> {
    py.detach(move || hmac_sm3_hash(&key, &data))
}

#[pyfunction]
fn derive_keys(
    py: Python<'_>,
    wrapping_key: Vec<u8>,
    salt: Vec<u8>,
) -> PyResult<(Vec<u8>, Vec<u8>)> {
    py.detach(move || derive(&wrapping_key, &salt))
        .map_err(crypto)
}

#[pyfunction]
#[pyo3(signature = (key, block, decrypt))]
fn sm4_block(py: Python<'_>, key: Vec<u8>, block: Vec<u8>, decrypt: bool) -> PyResult<Vec<u8>> {
    py.detach(move || sm4_rounds(&key, &block, decrypt).map(|opened| opened.to_vec()))
        .map_err(crypto)
}

#[pyfunction]
fn seal(
    py: Python<'_>,
    wrapping_key: Vec<u8>,
    salt: Vec<u8>,
    plaintext: Vec<u8>,
    aad: Vec<u8>,
    iv: Vec<u8>,
) -> PyResult<(Vec<u8>, Vec<u8>)> {
    py.detach(move || seal_record(&wrapping_key, &salt, &plaintext, &aad, &iv))
        .map_err(crypto)
}

#[pyfunction]
fn open_sealed(
    py: Python<'_>,
    wrapping_key: Vec<u8>,
    salt: Vec<u8>,
    iv: Vec<u8>,
    ciphertext: Vec<u8>,
    mac: Vec<u8>,
    aad: Vec<u8>,
) -> PyResult<Vec<u8>> {
    value_error(py.detach(move || open_record(&wrapping_key, &salt, &iv, &ciphertext, &mac, &aad)))
}

#[pymodule]
fn ai_memory_gm(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(sm3, module)?)?;
    module.add_function(wrap_pyfunction!(hmac_sm3, module)?)?;
    module.add_function(wrap_pyfunction!(derive_keys, module)?)?;
    module.add_function(wrap_pyfunction!(sm4_block, module)?)?;
    module.add_function(wrap_pyfunction!(seal, module)?)?;
    module.add_function(wrap_pyfunction!(open_sealed, module)?)?;
    Ok(())
}
