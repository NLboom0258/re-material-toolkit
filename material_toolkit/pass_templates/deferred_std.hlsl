// ============================================================================
// RE mmtr pass 模板: Deferred —— **std · 默认光照(PBR 语义输出)** —— 系统部分, 勿改
// 定位: 默认光照模式。材质只给 **PBR 语义**(表3a: BaseColor/Metallic/Roughness/Normal/
//       Emissive/Occlusion/Translucency); 光照/后处理由引擎做 —— 模板把语义打包进 GBuffer。
//       曝光(白点*曝光系数)由模板在 RT 输出前**自动**抵消, 材质无需感知(固有输入: Tonemap/WhitePtSrv)。
// 材质输入: `MaterialInput mi` —— **字段与构造由已添加的预设输入动态生成**(见 lib/semantic_inputs)。
// 依据: `deferred_env` 的打包逻辑; 接口/骨架用**我们的标准接口**(无 donor)。
// 与 deferred_std_custom 的区别: 后者直控 4 个原始 GBuffer RT(custom)。
// 组装方式: 本文件 + 用户的 MaterialMain(插入到下方标记行处)。
// ============================================================================

//__IFACE_BEGIN__
// (占位; 该 pass 的引擎资源依赖由**依赖系统**注入 —— 见 presets/<ver>/passes.json)
//__IFACE_END__

// ---- 输入签名(寄存器 0..5) ----
// 插值声明由**依赖系统**按 passes.json 生成(见下方标记行)。
struct PSIn
{
    float4 svpos : SV_Position;   // reg0
//__INTERP_DECL__
    bool isFrontFace : SV_IsFrontFace;   // 系统值须排在插值字段之后(D3D 签名规则); 不占插值寄存器
};

// ---- 输出签名(4 张 GBuffer) ----
struct PSOut
{
    float4 o0 : SV_Target0;
    float4 o1 : SV_Target1;
    float4 o2 : SV_Target2;
    float4 o3 : SV_Target3;
};

// ---- 材质输出(PBR 语义; 表3a; 打包/光照/后处理由模板+引擎做) ----
struct MaterialOutput
{
    float3 BaseColor;
    float  Metallic;
    float  Roughness;
    float3 NormalTS;       // 切线空间法线
    float3 Emissive;
    float  Occlusion;
    float  Translucency;   // >0 且 Metallic<=0 时为半透明
};

// ---- 材质输入(由已添加的预设输入决定; 生成器注入) ----
//__MINPUT_DEF__

// 法线八面体编码(等价原版)
float3 OctEncodeNormal(float3 n)
{
    float l1 = abs(n.x) + abs(n.y) + abs(n.z);
    float2 p = n.xy / l1;
    bool back = (n.z <= 0.0);
    float2 f;
    f.x = (p.x >= 0.0) ? (1.0 - abs(p.y)) : -(1.0 - abs(p.y));
    f.y = (p.y >= 0.0) ? (1.0 - abs(p.x)) : -(1.0 - abs(p.x));
    float2 r = back ? f : p;
    return float3(r * 0.5 + 0.5, 0.0);
}

//__MATERIAL_MAIN__

PSOut main(PSIn i)
{
    // ---- 1. 法线基(供 GBuffer 打包) ----
    float3 N = normalize(i.v1.xyz).xzy;
    float3 T = normalize(float3(i.v2.w, i.v3.y, i.v3.x));
    float3 B = cross(N, T);
    B = (i.v3.z < 0.0) ? -B : B;
    B = normalize(B);

    float2 ndc = i.svpos.xy * screenInverseSize * float2(2.0, -2.0) + float2(-1.0, 1.0);
    float2 vel = (i.v4.zw / i.v5.x) - ndc;

    // ---- 2. 材质逻辑(PBR 语义; 入参 = 动态生成的 MaterialInput) ----
    //__MINPUT_BUILD__
    MaterialOutput m = (MaterialOutput)0;   // 先清 0: out 参数不要求写全字段, 漏写不再是垃圾值
    MaterialMain(mi, m);

    // ---- 3. 打包进 GBuffer(引擎光照/后处理外置) ----
    float metallic = saturate(m.Metallic * 1.02 - 0.02);
    float translucency = m.Translucency;
    bool opaque = (metallic > 0.0) || (translucency <= 0.0);
    float o1w, darkFlag;
    if (opaque)
    {
        o1w = max(metallic, 0.04);
        darkFlag = 0.666667;
    }
    else
    {
        o1w = round(translucency * 15.49 + 0.5) * 0.0627451017 + 0.0313725509;
        darkFlag = 0.0;
    }

    float3 nt = normalize(m.NormalTS);
    float3 nrm = normalize(N * nt.z + T * nt.x + B * nt.y);
    // ---- 3b. 双面翻转(固定逻辑; 同原版 Deferred: 背面三角形翻转世界法线, 使光照方向一致) ----
    nrm = i.isFrontFace ? nrm : -nrm;
    float2 encN = OctEncodeNormal(nrm).xy;

    PSOut o;
    o.o0 = float4(m.Emissive, 0.0);
    o.o1 = float4(m.BaseColor, o1w);
    o.o2 = float4(encN, m.Roughness, gbufferTypeFlag * 0.333333343 + darkFlag);
    o.o3 = float4(m.Occlusion, vel, 1.0);

    // ---- 4. 曝光(固有输入; 材质不感知): 引擎会对 RT0 再乘 <白点*曝光> ⇒ 这里自动抵消 ----
    float _wp = asfloat(WhitePtSrv.Load(0));
    _wp = (useAutoExposure != 0) ? _wp : 1.0;
    _wp = _wp * exposureAdjustment;
    o.o0.rgb *= 1.0 / max(_wp, 0.0001);

    //__KEEPALIVE__
    return o;
}
