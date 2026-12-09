def main():
    nums = []
    while True:
        v = int(input())
        if v == 0:
            break
        nums.append(v)
    for a in range(len(nums) - 1):
        for b in range(a + 1, len(nums)):
            if nums[a] == nums[b]:
                for c in range(a + 1, b + 1):
                    nums[c] = None
    for x in nums:
        if x is not None:
            print(x)
main()
